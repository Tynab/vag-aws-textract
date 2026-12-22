"""Turn a Textract document-analysis result into plain text, page by page.

With the LAYOUT feature Textract returns layout blocks (titles, paragraphs, lists, tables,
headers, ...) in reading order, which keeps multi-column pages readable. Tables found by
the TABLES feature are written row by row ("cell | cell") in place of their raw lines.
Without layout blocks, lines are ordered top to bottom, then left to right.
"""

from collections import defaultdict
from collections.abc import Iterable
from typing import Any

Block = dict[str, Any]


def _child_ids(block: Block) -> list[str]:
    ids: list[str] = []
    for relation in block.get("Relationships") or []:
        if relation.get("Type") == "CHILD":
            ids.extend(relation.get("Ids") or [])
    return ids


def _position(block: Block) -> tuple[float, float]:
    box = (block.get("Geometry") or {}).get("BoundingBox") or {}
    return float(box.get("Top", 0)), float(box.get("Left", 0))


def _page(block: Block) -> int:
    return int(block.get("Page") or 1)


class _Document:
    def __init__(self, blocks: Iterable[Block]) -> None:
        self.blocks = [block for block in blocks if isinstance(block, dict)]
        self.by_id = {block["Id"]: block for block in self.blocks if "Id" in block}
        # Word id -> id of the table whose cell holds it.
        self.word_table: dict[str, str] = {}
        for table in self.of_type("TABLE"):
            for cell_id in _child_ids(table):
                cell = self.by_id.get(cell_id)
                if cell and cell.get("BlockType") == "CELL":
                    for word_id in _child_ids(cell):
                        self.word_table[word_id] = table["Id"]

    def of_type(self, block_type: str) -> list[Block]:
        return [block for block in self.blocks if block.get("BlockType") == block_type]

    def lines_under(self, block: Block, depth: int = 0) -> list[Block]:
        """LINE blocks under a layout block, following LAYOUT_LIST -> LAYOUT_TEXT -> LINE."""
        lines: list[Block] = []
        for child_id in _child_ids(block):
            child = self.by_id.get(child_id)
            if not child:
                continue
            kind = child.get("BlockType", "")
            if kind == "LINE":
                lines.append(child)
            elif kind.startswith("LAYOUT_") and depth < 3:
                lines.extend(self.lines_under(child, depth + 1))
        return lines

    def tables_for(self, layout: Block, lines: list[Block]) -> list[str]:
        table_ids: list[str] = []
        for child_id in _child_ids(layout):
            child = self.by_id.get(child_id)
            if child and child.get("BlockType") == "TABLE":
                table_ids.append(child_id)
        for line in lines:
            for word_id in _child_ids(line):
                table_id = self.word_table.get(word_id)
                if table_id:
                    table_ids.append(table_id)
        return list(dict.fromkeys(table_ids))

    def word_text(self, block_id: str) -> str:
        block = self.by_id.get(block_id) or {}
        if block.get("BlockType") == "SELECTION_ELEMENT":
            return "[x]" if block.get("SelectionStatus") == "SELECTED" else "[ ]"
        return str(block.get("Text") or "")

    def render_table(self, table_id: str) -> str:
        table = self.by_id[table_id]
        texts: dict[str, str] = {}
        for cell_id in _child_ids(table):
            cell = self.by_id.get(cell_id)
            if cell and cell.get("BlockType") == "CELL":
                texts[cell_id] = " ".join(
                    filter(None, (self.word_text(i) for i in _child_ids(cell)))
                )
        # A merged cell's words sit in the cells it covers; repeat its whole text in each of
        # them so every row (or column) keeps its label.
        for relation in table.get("Relationships") or []:
            if relation.get("Type") != "MERGED_CELL":
                continue
            for merged_id in relation.get("Ids") or []:
                parts = [cid for cid in _child_ids(self.by_id.get(merged_id) or {}) if cid in texts]
                merged_text = " ".join(filter(None, (texts[cid] for cid in parts)))
                for cid in parts:
                    texts[cid] = merged_text
        rows: dict[int, dict[int, str]] = defaultdict(dict)
        for cell_id, text in texts.items():
            cell = self.by_id[cell_id]
            rows[int(cell.get("RowIndex") or 1)][int(cell.get("ColumnIndex") or 1)] = text
        rendered = []
        for row_index in sorted(rows):
            cells = rows[row_index]
            width = max(cells)
            rendered.append(" | ".join(cells.get(column, "") for column in range(1, width + 1)))
        return "\n".join(line for line in rendered if line.strip(" |"))

    def in_tables(self, line: Block, tables: set[str]) -> bool:
        """Whether every word of the line sits in one of the given tables."""
        words = _child_ids(line)
        return bool(words) and all(self.word_table.get(word) in tables for word in words)


# Repeated on every page and useless for answering questions.
SKIPPED_LAYOUTS = {"LAYOUT_HEADER", "LAYOUT_FOOTER", "LAYOUT_PAGE_NUMBER"}


def _lines_by_position(lines: Iterable[Block]) -> list[str]:
    return [line["Text"] for line in sorted(lines, key=_position) if line.get("Text")]


def _page_text(document: _Document, layouts: list[Block], page_lines: list[Block]) -> str:
    # First find the tables that will be written as tables, so their words are not written
    # a second time as plain lines wherever else they appear on the page.
    table_ids: dict[str, list[str]] = {}
    for layout in layouts:
        if layout.get("BlockType") == "LAYOUT_TABLE":
            tables = document.tables_for(layout, document.lines_under(layout))
            rendered = [table for table in tables if document.render_table(table)]
            if rendered:
                table_ids[layout["Id"]] = rendered
    rendered_tables = {table for tables in table_ids.values() for table in tables}

    parts: list[str] = []
    used_lines: set[str] = {
        line["Id"] for line in page_lines if document.in_tables(line, rendered_tables)
    }
    written_tables: set[str] = set()
    for layout in layouts:
        lines = [line for line in document.lines_under(layout) if line["Id"] not in used_lines]
        used_lines.update(line["Id"] for line in lines)
        if layout.get("BlockType") in SKIPPED_LAYOUTS:
            continue
        for table in table_ids.get(layout.get("Id", ""), []):
            if table not in written_tables:
                written_tables.add(table)
                parts.append(document.render_table(table))
        # Captions or notes inside a table area but outside every cell stay as text.
        if text := "\n".join(line["Text"] for line in lines if line.get("Text")):
            parts.append(text)
    leftover = [line for line in page_lines if line.get("Id") not in used_lines]
    parts.extend(_lines_by_position(leftover))
    return "\n\n".join(parts)


def extract_pages(result: dict[str, Any]) -> dict[int, str]:
    document = _Document(result.get("Blocks") or [])
    lines_by_page: dict[int, list[Block]] = defaultdict(list)
    for line in document.of_type("LINE"):
        if line.get("Text"):
            lines_by_page[_page(line)].append(line)
    layouts_by_page: dict[int, list[Block]] = defaultdict(list)
    for block in document.blocks:
        if str(block.get("BlockType", "")).startswith("LAYOUT_"):
            layouts_by_page[_page(block)].append(block)

    pages: dict[int, str] = {}
    for page in sorted(set(lines_by_page) | set(layouts_by_page)):
        layouts = layouts_by_page.get(page)
        page_lines = lines_by_page.get(page, [])
        if layouts:
            text = _page_text(document, layouts, page_lines)
        else:
            text = "\n".join(_lines_by_position(page_lines))
        if text.strip():
            pages[page] = text
    return pages
