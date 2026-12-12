"""Shared Markdown handling for report citations and verified sections."""
import re

from markdown_it import MarkdownIt


CITATION_GROUP = re.compile(r"\[[ \t]*(S\d+(?:(?:[ \t]*[,;][ \t]*|[ \t]+)S\d+)*)[ \t]*\]")
SOURCE_ID = re.compile(r"S\d+")


def cited_source_ids(markdown):
    return {source_id for group in CITATION_GROUP.findall(markdown) for source_id in SOURCE_ID.findall(group)}


def link_citations(markdown, targets):
    """Resolve bracketed IDs individually, preserving explicit Markdown links."""
    def replace(match):
        if markdown[match.end():match.end() + 1] == "(":
            return match[0]
        return "".join(f"[{sid}]({targets[sid]})" if sid in targets else f"[{sid}]"
                       for sid in SOURCE_ID.findall(match[1]))
    return CITATION_GROUP.sub(replace, markdown)


def insert_checked_sections(article, sections, fallback_title):
    """Keep the answer before tables computed by the harness."""
    if not sections:
        return article
    article = article.strip()
    title, _, body = article.partition("\n")
    if not title.startswith("# "):
        title, body = fallback_title, article
    body = body.lstrip()
    blocks = MarkdownIt("commonmark").enable("table").parse(body)
    lead = ""
    if blocks and blocks[0].type == "paragraph_open":
        end = blocks[0].map[1]
        lines = body.splitlines(keepends=True)
        lead = "".join(lines[:end]).strip()
        body = "".join(lines[end:]).lstrip()
    return "\n\n".join(block for block in (title, lead, *sections, body) if block)
