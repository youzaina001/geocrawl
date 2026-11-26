# ADR index guardrail
"""docs/adr/README.md indexes every ADR with active geocrawl decisions first."""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ADR_DIR = REPO / "docs" / "adr"
ADR_INDEX = ADR_DIR / "README.md"
README = REPO / "README.md"

ADR_FILE_RE = re.compile(r"^(\d{4})-[a-z0-9-]+\.md$")
LINK_RE = re.compile(r"\]\(([^)#]+)(?:#([^)]*))?\)")
ROW_LINK_RE = re.compile(
    r"^\|\s*\[[^\]]+\]\((\d{4}-[a-z0-9-]+\.md)\)\s*\|\s*([^|]+?)\s*\|", re.MULTILINE
)


def _anchors(markdown: str) -> set[str]:
    headings = re.findall(r"^#+ (.+)$", markdown, flags=re.MULTILINE)
    return {re.sub(r"[^a-z0-9 -]", "", h.lower()).replace(" ", "-") for h in headings}


def _adr_files() -> list[Path]:
    return sorted(p for p in ADR_DIR.glob("*.md") if ADR_FILE_RE.match(p.name))


def _sections(markdown: str) -> list[tuple[str, str]]:
    matches = list(re.finditer(r"^## (.+)$", markdown, flags=re.MULTILINE))
    sections: list[tuple[str, str]] = []
    for i, match in enumerate(matches):
        start = match.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(markdown)
        sections.append((match.group(1).strip(), markdown[start:end]))
    return sections


def test_adr_index_exists_and_has_no_em_or_en_dashes() -> None:
    assert ADR_INDEX.is_file(), "docs/adr/README.md is missing"
    content = ADR_INDEX.read_text(encoding="utf-8")
    assert "\u2014" not in content, "em dash (U+2014) found in docs/adr/README.md"
    assert "\u2013" not in content, "en dash (U+2013) found in docs/adr/README.md"


def test_adr_index_covers_every_adr_file_exactly_once() -> None:
    content = ADR_INDEX.read_text(encoding="utf-8")
    expected = [p.name for p in _adr_files()]
    assert len(expected) >= 23

    linked_adrs = [
        target
        for target, _anchor in LINK_RE.findall(content)
        if ADR_FILE_RE.match(target)
    ]
    assert len(linked_adrs) == len(set(linked_adrs)), (
        f"duplicate ADR links: {linked_adrs}"
    )
    assert set(linked_adrs) == set(expected), (
        f"missing={sorted(set(expected) - set(linked_adrs))}, "
        f"unexpected={sorted(set(linked_adrs) - set(expected))}"
    )


def test_adr_docs_relative_links_and_anchors_resolve() -> None:
    assert ADR_INDEX.is_file(), "docs/adr/README.md is missing"
    repo_root = REPO.resolve()
    for doc in [ADR_INDEX, *_adr_files()]:
        text = doc.read_text(encoding="utf-8")
        for target, anchor in LINK_RE.findall(text):
            if "://" in target or target.startswith("mailto:"):
                continue
            resolved = (doc.parent / target).resolve()
            assert resolved.is_relative_to(repo_root), (
                f"{doc.name}: {target} escapes repo"
            )
            assert resolved.exists(), f"{doc.name}: broken link {target}"
            if anchor:
                assert resolved.is_file(), (
                    f"{doc.name}: anchor target is not a file {target}"
                )
                assert anchor in _anchors(resolved.read_text(encoding="utf-8")), (
                    f"{doc.name}: broken anchor {target}#{anchor}"
                )


def test_active_geocrawl_adrs_precede_legacy_adrs_with_accurate_statuses() -> None:
    content = ADR_INDEX.read_text(encoding="utf-8")
    sections = _sections(content)
    assert len(sections) == 2, (
        f"expected active and historical sections, got {[s[0] for s in sections]}"
    )

    active_heading, active_body = sections[0]
    legacy_heading, legacy_body = sections[1]
    assert "active" in active_heading.lower()
    assert "geocrawl" in active_heading.lower()
    assert any(
        word in legacy_heading.lower() for word in ("historical", "archived", "legacy")
    )

    active_rows = ROW_LINK_RE.findall(active_body)
    legacy_rows = ROW_LINK_RE.findall(legacy_body)

    expected_active = [p.name for p in _adr_files() if int(p.name[:4]) >= 16]
    expected_legacy = [p.name for p in _adr_files() if int(p.name[:4]) <= 15]

    assert [name for name, _status in active_rows] == expected_active
    assert [name for name, _status in legacy_rows] == expected_legacy

    status_by_file = dict(active_rows + legacy_rows)
    for adr_file in _adr_files():
        text = adr_file.read_text(encoding="utf-8")
        is_archived = "_Status: archived" in text
        label = status_by_file[adr_file.name].lower()
        if is_archived:
            assert label.startswith("archived"), (
                f"{adr_file.name} is archived but labeled {label!r}"
            )
        else:
            assert label.startswith("active"), (
                f"{adr_file.name} is active but labeled {label!r}"
            )


def test_readme_references_adr_index() -> None:
    readme_text = README.read_text(encoding="utf-8")
    targets = {target for target, _anchor in LINK_RE.findall(readme_text)}
    assert "docs/adr/README.md" in targets, (
        "README.md should link to docs/adr/README.md"
    )
