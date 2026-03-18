#!/usr/bin/env python3
"""Extract readable summaries from RDF bibliography files, with Zotero/EndNote-friendly heuristics."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable
from urllib.parse import unquote, urlparse
from xml.etree import ElementTree as ET

RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
IDENTITY_ATTRS = {
    f"{{{RDF_NS}}}about",
    f"{{{RDF_NS}}}ID",
    f"{{{RDF_NS}}}nodeID",
    f"{{{RDF_NS}}}resource",
}
RESOURCE_ATTR = f"{{{RDF_NS}}}resource"
ABOUT_ATTR = f"{{{RDF_NS}}}about"
ID_ATTR = f"{{{RDF_NS}}}ID"
NODE_ID_ATTR = f"{{{RDF_NS}}}nodeID"
VALUE_ATTR = f"{{{RDF_NS}}}value"
PARSE_TYPE_ATTR = f"{{{RDF_NS}}}parseType"
CONTAINER_NAMES = {"seq", "bag", "alt"}
DOI_RE = re.compile(r"10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.IGNORECASE)
URL_RE = re.compile(r"https?://[^\s<>\")]+", re.IGNORECASE)
BIB_TYPES = {
    "Article",
    "Book",
    "BookSection",
    "Document",
    "Thesis",
    "Letter",
    "Manuscript",
    "Interview",
    "MotionPicture",
    "Illustration",
    "Report",
    "Legislation",
    "Patent",
    "Image",
    "Recording",
    "ConferenceProceedings",
    "Data",
}
CONTAINER_TYPES = {"Journal", "Book", "Series", "Website", "Forum", "Blog", "Periodical", "Newspaper", "CourtReporter", "Part"}
PERSON_TYPES = {"Person"}
ORGANIZATION_TYPES = {"Organization"}
ATTACHMENT_TYPES = {"Attachment"}
NOTE_TYPES = {"Memo"}
COLLECTION_TYPES = {"Collection"}
ROLE_PRIORITY = [
    "authors",
    "editors",
    "contributors",
    "recipients",
    "interviewers",
    "translators",
    "seriesEditors",
]
ROLE_HINTS = {
    "authors",
    "author",
    "creators",
    "creator",
    "editors",
    "editor",
    "contributors",
    "contributor",
    "recipients",
    "recipient",
    "interviewers",
    "interviewer",
    "translators",
    "translator",
    "serieseditors",
    "serieseditor",
}
PREFERRED_TITLE_KEYS = ["title", "name", "shortTitle"]
PREFERRED_ABSTRACT_KEYS = ["abstract", "abstractNote", "description", "summary"]
PREFERRED_KEYWORD_KEYS = ["subject", "keyword", "keywords", "tag"]
PREFERRED_DATE_KEYS = ["date", "issued", "year", "created", "modified"]
PREFERRED_ID_KEYS = ["identifier", "isbn", "issn", "pmid", "doi"]
PREFERRED_URL_KEYS = ["url", "homepage", "link"]
PREFERRED_PUBLICATION_KEYS = ["publicationTitle", "journal", "source", "periodical", "container-title"]


@dataclass
class GraphNode:
    node_id: str
    tag: str
    source_file: str
    top_level: bool = False
    text_props: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    ref_props: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    attr_props: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))


class RdfGraphBuilder:
    def __init__(self, source_file: Path):
        self.source_file = source_file
        self.nodes: dict[str, GraphNode] = {}
        self._counter = 0

    def make_blank_id(self) -> str:
        self._counter += 1
        return f"_:inline-{self._counter}"

    def node_id_for_element(self, element: ET.Element) -> str:
        if ABOUT_ATTR in element.attrib:
            return normalize_space(element.attrib[ABOUT_ATTR])
        if ID_ATTR in element.attrib:
            return f"#{normalize_space(element.attrib[ID_ATTR])}"
        if NODE_ID_ATTR in element.attrib:
            return f"_:{normalize_space(element.attrib[NODE_ID_ATTR])}"
        return self.make_blank_id()

    def ensure_node(self, node_id: str, tag: str, top_level: bool) -> GraphNode:
        node = self.nodes.get(node_id)
        if node is None:
            node = GraphNode(node_id=node_id, tag=tag, source_file=str(self.source_file), top_level=top_level)
            self.nodes[node_id] = node
        else:
            node.top_level = node.top_level or top_level
        return node

    def parse_node(self, element: ET.Element, top_level: bool = False) -> str:
        node_id = self.node_id_for_element(element)
        node = self.ensure_node(node_id, local_name(element.tag), top_level)

        for attr_name, attr_value in element.attrib.items():
            if attr_name in IDENTITY_ATTRS or not attr_value:
                continue
            add_value(node.attr_props, local_name(attr_name), attr_value)

        for child in list(element):
            self.parse_property(node, child)
        return node_id

    def parse_property(self, node: GraphNode, prop_element: ET.Element) -> None:
        prop = local_name(prop_element.tag)

        for attr_name, attr_value in prop_element.attrib.items():
            if not attr_value:
                continue
            if attr_name == RESOURCE_ATTR:
                add_value(node.ref_props, prop, attr_value)
            elif attr_name not in IDENTITY_ATTRS and attr_name != PARSE_TYPE_ATTR:
                add_value(node.attr_props, f"{prop}@{local_name(attr_name)}", attr_value)

        if RESOURCE_ATTR in prop_element.attrib:
            text = normalize_space(prop_element.text or "")
            if text:
                add_value(node.text_props, prop, text)
            return

        children = list(prop_element)
        if not children:
            if prop_element.text:
                add_value(node.text_props, prop, prop_element.text)
            return

        if len(children) == 1 and local_name(children[0].tag).lower() in CONTAINER_NAMES:
            self.parse_container_property(node, prop, children[0])
            return

        nested_resource_found = False
        for child in children:
            if local_name(child.tag).lower() in CONTAINER_NAMES:
                self.parse_container_property(node, prop, child)
                nested_resource_found = True
                continue
            nested_id = self.parse_node(child, top_level=False)
            add_value(node.ref_props, prop, nested_id)
            nested_resource_found = True

        if not nested_resource_found:
            text = collapse_text(prop_element)
            if text:
                add_value(node.text_props, prop, text)
        elif prop_element.text and prop_element.text.strip():
            add_value(node.text_props, prop, prop_element.text)

    def parse_container_property(self, node: GraphNode, prop: str, container: ET.Element) -> None:
        for item in list(container):
            if RESOURCE_ATTR in item.attrib:
                add_value(node.ref_props, prop, item.attrib[RESOURCE_ATTR])
                continue
            children = list(item)
            if children:
                for child in children:
                    nested_id = self.parse_node(child, top_level=False)
                    add_value(node.ref_props, prop, nested_id)
            else:
                text = collapse_text(item)
                if text:
                    add_value(node.text_props, prop, text)


def normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    if ":" in tag:
        return tag.rsplit(":", 1)[1]
    return tag


def singularize(value: str) -> str:
    if value.endswith("ies") and len(value) > 3:
        return value[:-3] + "y"
    if value.endswith("s") and len(value) > 1:
        return value[:-1]
    return value


def add_value(target: dict[str, list[str]], key: str, value: str) -> None:
    value = normalize_space(value)
    if not value:
        return
    bucket = target.setdefault(key, [])
    if value not in bucket:
        bucket.append(value)


def collapse_text(element: ET.Element) -> str:
    pieces: list[str] = []

    def visit(node: ET.Element) -> None:
        if node.text and node.text.strip():
            pieces.append(node.text.strip())
        for child in list(node):
            visit(child)
            if child.tail and child.tail.strip():
                pieces.append(child.tail.strip())

    visit(element)
    return normalize_space(" ".join(pieces))


def read_text_fallback(path: Path) -> str:
    for encoding in ("utf-8", "utf-8-sig", "gb18030", "latin-1"):
        try:
            return path.read_text(encoding=encoding)
        except UnicodeDecodeError:
            continue
    return path.read_text(encoding="utf-8", errors="replace")


def discover_rdf_files(paths: Iterable[str]) -> list[Path]:
    discovered: list[Path] = []
    for raw in paths:
        path = Path(raw).expanduser()
        if not path.exists():
            raise FileNotFoundError(f"Path not found: {path}")
        if path.is_file():
            if path.suffix.lower() == ".rdf":
                discovered.append(path.resolve())
            continue
        for child in path.rglob("*"):
            if child.is_file() and child.suffix.lower() == ".rdf":
                discovered.append(child.resolve())
    unique: list[Path] = []
    seen: set[str] = set()
    for path in sorted(discovered):
        key = str(path)
        if key not in seen:
            unique.append(path)
            seen.add(key)
    return unique


def text_values(node: GraphNode, *keys: str) -> list[str]:
    values: list[str] = []
    lowered = {key.lower() for key in keys}
    for prop, bucket in node.text_props.items():
        if prop.lower() in lowered:
            for value in bucket:
                if value not in values:
                    values.append(value)
    return values


def ref_values(node: GraphNode, *keys: str) -> list[str]:
    values: list[str] = []
    lowered = {key.lower() for key in keys}
    for prop, bucket in node.ref_props.items():
        if prop.lower() in lowered:
            for value in bucket:
                if value not in values:
                    values.append(value)
    return values


def first_value(values: list[str]) -> str | None:
    return values[0] if values else None


def item_type(node: GraphNode) -> str | None:
    return first_value(text_values(node, "itemType"))


def node_type_locals(node: GraphNode) -> list[str]:
    locals_: list[str] = [node.tag]
    for ref in ref_values(node, "type"):
        locals_.append(local_name(ref))
    seen: list[str] = []
    for value in locals_:
        if value not in seen:
            seen.append(value)
    return seen


def node_kind(node: GraphNode | None) -> str:
    if node is None:
        return "missing"
    types = set(node_type_locals(node))
    zotero_item_type = (item_type(node) or "").lower()
    if zotero_item_type == "attachment" or types & ATTACHMENT_TYPES:
        return "attachment"
    if zotero_item_type == "note" or types & NOTE_TYPES:
        return "note"
    if types & COLLECTION_TYPES:
        return "collection"
    if types & PERSON_TYPES:
        return "person"
    if types & ORGANIZATION_TYPES:
        return "organization"
    if types & CONTAINER_TYPES:
        return "container"
    if zotero_item_type or types & BIB_TYPES:
        return "bibliographic"
    return "generic"


def preferred_text(node: GraphNode, keys: list[str]) -> str | None:
    for key in keys:
        value = first_value(text_values(node, key))
        if value:
            return value
    return None


def resolve_person_name(node: GraphNode) -> str | None:
    given = first_value(text_values(node, "givenName", "firstName")) or ""
    surname = first_value(text_values(node, "surname", "lastName", "familyName")) or ""
    full = normalize_space(f"{given} {surname}")
    if full:
        return full
    for keys in (["name"], ["title"], ["nick"], ["label"]):
        value = preferred_text(node, keys)
        if value:
            return value
    return None


def resolve_literal_or_named_refs(nodes: dict[str, GraphNode], refs: Iterable[str]) -> list[str]:
    values: list[str] = []
    for ref in refs:
        ref_node = nodes.get(ref)
        if ref_node is None:
            value = normalize_space(ref)
        elif node_kind(ref_node) == "person":
            value = resolve_person_name(ref_node) or ref_node.node_id
        else:
            value = preferred_text(ref_node, PREFERRED_TITLE_KEYS + ["value", "path", "name"]) or ref_node.node_id
        if value and value not in values:
            values.append(value)
    return values


def creator_roles(node: GraphNode, nodes: dict[str, GraphNode]) -> dict[str, list[str]]:
    roles: dict[str, list[str]] = {}
    candidate_keys: dict[str, str] = {}
    for key, refs in node.ref_props.items():
        lower = key.lower()
        if lower in ROLE_HINTS or any(nodes.get(ref) and node_kind(nodes.get(ref)) == "person" for ref in refs):
            candidate_keys.setdefault(lower, key)
    for key in node.text_props:
        lower = key.lower()
        if lower in ROLE_HINTS:
            candidate_keys.setdefault(lower, key)

    ordered_lowers: list[str] = []
    for key in ROLE_PRIORITY:
        lower = key.lower()
        if lower in candidate_keys and lower not in ordered_lowers:
            ordered_lowers.append(lower)
    for lower in sorted(candidate_keys):
        if lower not in ordered_lowers:
            ordered_lowers.append(lower)

    for lower in ordered_lowers:
        key = candidate_keys[lower]
        values: list[str] = []
        for ref in node.ref_props.get(key, []):
            ref_node = nodes.get(ref)
            if ref_node and node_kind(ref_node) == "person":
                name = resolve_person_name(ref_node)
                if name and name not in values:
                    values.append(name)
        for text in node.text_props.get(key, []):
            if text not in values:
                values.append(text)
        if values:
            roles[singularize(key)] = values
    return roles


def extract_doi(candidates: Iterable[str]) -> str | None:
    for value in candidates:
        match = DOI_RE.search(value)
        if match:
            return match.group(0).rstrip(".;,)")
    return None


def extract_urls(candidates: Iterable[str]) -> list[str]:
    urls: list[str] = []
    for value in candidates:
        candidate = value.strip()
        for match in URL_RE.finditer(candidate):
            url = match.group(0).rstrip(".;,)")
            if url not in urls:
                urls.append(url)
        doi = extract_doi([candidate])
        if doi:
            doi_url = f"https://doi.org/{doi}"
            if doi_url not in urls:
                urls.append(doi_url)
    return urls


def resolve_attachment_path(source_file: Path, raw_path: str | None) -> tuple[str | None, bool]:
    if not raw_path:
        return None, False
    raw_path = raw_path.strip()
    if not raw_path:
        return None, False
    parsed = urlparse(raw_path)
    candidate: Path
    if parsed.scheme == "file":
        candidate = Path(unquote(parsed.path.lstrip("/")))
    else:
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = (source_file.parent / candidate).resolve()
    return str(candidate), candidate.exists()


def follow_container_titles(node: GraphNode, nodes: dict[str, GraphNode], visited: set[str] | None = None) -> list[str]:
    visited = set(visited or set())
    titles: list[str] = []
    for ref in ref_values(node, "isPartOf"):
        if ref in visited:
            continue
        visited.add(ref)
        ref_node = nodes.get(ref)
        if ref_node is None:
            if ref not in titles:
                titles.append(ref)
            continue
        title = preferred_text(ref_node, PREFERRED_TITLE_KEYS)
        if title and title not in titles and node_kind(ref_node) in {"container", "generic"}:
            titles.append(title)
        for nested in follow_container_titles(ref_node, nodes, visited):
            if nested not in titles:
                titles.append(nested)
    return titles


def summarize_attachment(node: GraphNode, source_file: Path) -> dict[str, object]:
    raw_path = preferred_text(node, ["path"])
    resolved_path, exists = resolve_attachment_path(source_file, raw_path)
    source_uri = node.node_id if URL_RE.match(node.node_id) else None
    url_candidates = text_values(node, *PREFERRED_URL_KEYS) + text_values(node, "identifier")
    if raw_path:
        url_candidates.append(raw_path)
    if source_uri:
        url_candidates.append(source_uri)
    return {
        "title": preferred_text(node, PREFERRED_TITLE_KEYS),
        "path": raw_path,
        "resolved_path": resolved_path,
        "resolved_exists": exists,
        "urls": extract_urls(url_candidates),
        "source_uri": source_uri,
        "item_type": item_type(node),
    }


def summarize_note(node: GraphNode) -> str | None:
    return preferred_text(node, ["value", "note", "description", "title"])


def build_collection_members(nodes: dict[str, GraphNode]) -> dict[str, list[str]]:
    membership: dict[str, list[str]] = defaultdict(list)
    for node in nodes.values():
        if node_kind(node) != "collection":
            continue
        collection_title = preferred_text(node, PREFERRED_TITLE_KEYS) or node.node_id
        for ref in ref_values(node, "hasPart"):
            bucket = membership.setdefault(ref, [])
            if collection_title not in bucket:
                bucket.append(collection_title)
    return membership


def summarize_bibliographic_nodes(source_file: Path, nodes: dict[str, GraphNode]) -> list[dict[str, object]]:
    collection_members = build_collection_members(nodes)
    records: list[dict[str, object]] = []
    index = 0
    for node in nodes.values():
        if node_kind(node) != "bibliographic" or not node.top_level:
            continue
        index += 1
        roles = creator_roles(node, nodes)
        authors = roles.get("author") or roles.get("creator") or roles.get("contributor") or []
        identifiers = text_values(node, *PREFERRED_ID_KEYS)
        source_uri = node.node_id if URL_RE.match(node.node_id) or node.node_id.startswith("urn:") else None
        doi = extract_doi(identifiers + text_values(node, "doi", "identifier"))
        url_candidates = identifiers + text_values(node, *PREFERRED_URL_KEYS) + [ref for ref in ref_values(node, *PREFERRED_URL_KEYS)]
        if source_uri:
            url_candidates.append(source_uri)
        attachments = []
        for ref in ref_values(node, "link"):
            attachment_node = nodes.get(ref)
            if attachment_node and node_kind(attachment_node) == "attachment":
                attachments.append(summarize_attachment(attachment_node, source_file))
        notes = []
        for ref in ref_values(node, "isReferencedBy"):
            note_node = nodes.get(ref)
            if note_node and node_kind(note_node) == "note":
                note = summarize_note(note_node)
                if note and note not in notes:
                    notes.append(note)
        publication = preferred_text(node, PREFERRED_PUBLICATION_KEYS)
        container_titles = follow_container_titles(node, nodes)
        if not publication and container_titles:
            publication = container_titles[0]
        record = {
            "source_file": str(source_file),
            "record_index": index,
            "record_type": node.tag,
            "item_type": item_type(node),
            "source_uri": source_uri,
            "title": preferred_text(node, PREFERRED_TITLE_KEYS),
            "authors": authors,
            "creator_roles": roles,
            "abstract": preferred_text(node, PREFERRED_ABSTRACT_KEYS),
            "keywords": text_values(node, *PREFERRED_KEYWORD_KEYS),
            "publication": publication,
            "container_titles": container_titles,
            "date": preferred_text(node, PREFERRED_DATE_KEYS),
            "doi": doi,
            "identifiers": identifiers,
            "urls": extract_urls(url_candidates),
            "attachments": attachments,
            "notes": notes,
            "collections": collection_members.get(node.node_id, []),
            "fields": {key: list(values) for key, values in sorted(node.text_props.items())},
            "linked_fields": {key: resolve_literal_or_named_refs(nodes, values) for key, values in sorted(node.ref_props.items())},
        }
        records.append(record)
    return records


def parse_rdf_file(path: Path) -> dict[str, object]:
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:
        text = read_text_fallback(path)
        return {
            "source_file": str(path),
            "mode": "raw-text",
            "records": [
                {
                    "source_file": str(path),
                    "record_index": 1,
                    "record_type": "raw-text",
                    "item_type": None,
                    "source_uri": None,
                    "title": None,
                    "authors": [],
                    "creator_roles": {},
                    "abstract": None,
                    "keywords": [],
                    "publication": None,
                    "container_titles": [],
                    "date": None,
                    "doi": extract_doi([text]),
                    "identifiers": [],
                    "urls": extract_urls([text]),
                    "attachments": [],
                    "notes": [],
                    "collections": [],
                    "fields": {"raw_text": [text[:8000]]},
                    "linked_fields": {},
                }
            ],
        }

    builder = RdfGraphBuilder(path)
    children = list(root)
    if children:
        for child in children:
            builder.parse_node(child, top_level=True)
    else:
        builder.parse_node(root, top_level=True)
    records = summarize_bibliographic_nodes(path, builder.nodes)
    if not records:
        fallback_fields: dict[str, list[str]] = defaultdict(list)
        for node in builder.nodes.values():
            if node.top_level:
                add_value(fallback_fields, node.tag, preferred_text(node, PREFERRED_TITLE_KEYS + ["value", "path"]) or node.node_id)
        records = [
            {
                "source_file": str(path),
                "record_index": 1,
                "record_type": "rdf-xml",
                "item_type": None,
                "source_uri": None,
                "title": None,
                "authors": [],
                "creator_roles": {},
                "abstract": None,
                "keywords": [],
                "publication": None,
                "container_titles": [],
                "date": None,
                "doi": None,
                "identifiers": [],
                "urls": [],
                "attachments": [],
                "notes": [],
                "collections": [],
                "fields": {key: list(values) for key, values in sorted(fallback_fields.items())},
                "linked_fields": {},
            }
        ]
    return {
        "source_file": str(path),
        "mode": "rdf-xml",
        "records": records,
    }


def to_markdown(results: list[dict[str, object]]) -> str:
    lines = ["# RDF Extraction Summary", ""]
    total_records = sum(len(result.get("records", [])) for result in results)
    lines.append(f"- Files parsed: {len(results)}")
    lines.append(f"- Records extracted: {total_records}")
    lines.append("")

    for result in results:
        lines.append(f"## File: `{result['source_file']}`")
        lines.append(f"- Mode: `{result['mode']}`")
        lines.append("")
        for record in result.get("records", []):
            record_label = record.get("item_type") or record.get("record_type")
            lines.append(f"### Record {record['record_index']}: {record_label}")
            if record.get("title"):
                lines.append(f"- Title: {record['title']}")
            if record.get("authors"):
                lines.append(f"- Authors: {'; '.join(record['authors'])}")
            roles = record.get("creator_roles") or {}
            for role, names in roles.items():
                if role == "author" or not names:
                    continue
                lines.append(f"- {role.title()}s: {'; '.join(names)}")
            if record.get("publication"):
                lines.append(f"- Publication: {record['publication']}")
            if record.get("container_titles"):
                lines.append(f"- Containers: {'; '.join(record['container_titles'])}")
            if record.get("date"):
                lines.append(f"- Date: {record['date']}")
            if record.get("doi"):
                lines.append(f"- DOI: {record['doi']}")
            if record.get("keywords"):
                lines.append(f"- Keywords: {'; '.join(record['keywords'])}")
            if record.get("urls"):
                lines.append(f"- URLs: {'; '.join(record['urls'])}")
            if record.get("collections"):
                lines.append(f"- Collections: {'; '.join(record['collections'])}")
            if record.get("source_uri"):
                lines.append(f"- Source URI: {record['source_uri']}")
            attachments = record.get("attachments") or []
            if attachments:
                lines.append("- Attachments:")
                for attachment in attachments:
                    parts = []
                    if attachment.get("title"):
                        parts.append(attachment["title"])
                    if attachment.get("path"):
                        parts.append(f"path={attachment['path']}")
                    if attachment.get("resolved_path"):
                        parts.append(f"resolved={attachment['resolved_path']}")
                    if attachment.get("resolved_exists"):
                        parts.append("exists=yes")
                    elif attachment.get("resolved_path"):
                        parts.append("exists=no")
                    if attachment.get("urls"):
                        parts.append(f"urls={'; '.join(attachment['urls'])}")
                    lines.append(f"  - {' | '.join(parts)}")
            notes = record.get("notes") or []
            if notes:
                lines.append("- Notes:")
                for note in notes:
                    lines.append(f"  - {note}")
            if record.get("abstract"):
                lines.append("- Abstract:")
                lines.append("")
                lines.append(record["abstract"])
                lines.append("")
            lines.append("- Fields:")
            for key, values in sorted((record.get("fields") or {}).items()):
                lines.append(f"  - {key}: {'; '.join(values)}")
            linked_fields = record.get("linked_fields") or {}
            if linked_fields:
                lines.append("- Linked Fields:")
                for key, values in sorted(linked_fields.items()):
                    lines.append(f"  - {key}: {'; '.join(values)}")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Extract readable summaries from RDF bibliography files or directories.")
    parser.add_argument("paths", nargs="+", help="RDF files or directories to scan recursively for .rdf files")
    parser.add_argument("--format", choices=["markdown", "json"], default="markdown", help="Output format")
    parser.add_argument("--output", help="Optional output file path")
    args = parser.parse_args()

    rdf_files = discover_rdf_files(args.paths)
    if not rdf_files:
        message = "No .rdf files found."
        if args.output:
            output_path = Path(args.output)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(message + "\n", encoding="utf-8")
        else:
            print(message)
        return 0

    results = [parse_rdf_file(path) for path in rdf_files]
    rendered = json.dumps(results, indent=2, ensure_ascii=False) if args.format == "json" else to_markdown(results)

    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())