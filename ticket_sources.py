"""Normalized input for ticket analysis."""
from dataclasses import dataclass, field


MAX_PAGES_PER_CHUNK = 12


@dataclass(frozen=True)
class SourceSection:
    content: str
    page: int | None = None


@dataclass(frozen=True)
class AnalysisSource:
    source_type: str
    source_name: str
    sections: tuple[SourceSection, ...]
    metadata: dict = field(default_factory=dict)

    @property
    def content(self):
        return "\n".join(section.content for section in self.sections)


def normalize_notion(ticket, url):
    metadata = {key: value for key, value in ticket.items() if key not in {"title", "content"}}
    metadata["url"] = url
    return AnalysisSource("notion", ticket["title"], (SourceSection(ticket["content"]),), metadata)


def normalize_pdf(filename, pages):
    return AnalysisSource(
        "pdf", filename,
        tuple(SourceSection(content, page) for page, content in enumerate(pages, 1)),
        {"page_count": len(pages), "unreadable_page_count": sum(not content.strip() for content in pages)},
    )


def split_section(content, limit):
    while len(content) > limit:
        window = content[:limit + 1]
        for separator in ("\n\n## ", "\n\n[Table]", "\n\n", "\n", " "):
            end = window.rfind(separator, limit // 2, limit + len(separator))
            if 0 < end <= limit:
                break
        else:
            end = limit
        yield content[:end].rstrip()
        content = content[end:].lstrip()
    if content:
        yield content


def pdf_chunks(source, limit):
    """Pack complete pages where possible, splitting oversized pages at section boundaries."""
    parts = []
    pages = set()
    size = 0
    for section in source.sections:
        marker = f"[PDF · p.{section.page}]\n"
        for content in split_section(section.content.strip(), limit - len(marker)):
            page_limit_reached = section.page not in pages and len(pages) == MAX_PAGES_PER_CHUNK
            if parts and (size + 2 + len(marker) + len(content) > limit or page_limit_reached):
                yield "\n\n".join(parts), frozenset(pages)
                parts, pages, size = [], set(), 0
            parts.append(marker + content)
            pages.add(section.page)
            size += len(parts[-1]) + (2 if len(parts) > 1 else 0)
    if parts:
        yield "\n\n".join(parts), frozenset(pages)
