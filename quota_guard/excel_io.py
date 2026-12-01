"""Read quota spreadsheets without depending on worksheet names or styling."""
from __future__ import annotations

from contextlib import ExitStack, closing
from dataclasses import dataclass
from io import BytesIO
from itertools import zip_longest
from pathlib import Path
from zipfile import ZipFile

from defusedxml.minidom import parseString
from openpyxl import load_workbook
from openpyxl.utils.cell import column_index_from_string, coordinate_from_string, get_column_letter, range_boundaries
from openpyxl.xml.constants import SHEET_MAIN_NS

from .core import GuardError, HEADERS, Person, clean_name, money

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_EXPANDED_BYTES = 64 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 1000
MAX_ROWS = 20000
MAX_SCANNED_CELLS = 1000000


def _blank(value) -> bool:
    return value is None or isinstance(value, str) and not value.strip()


def _read_package(path: Path) -> bytes:
    # Validate and parse one immutable snapshot, even if Excel saves during import.
    with path.open("rb") as source:
        data = source.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise GuardError("表格超过 10 MB，请只保留要导入的人员与额度。")
    with ZipFile(BytesIO(data)) as archive:
        entries = archive.infolist()
        if (len(entries) > MAX_ARCHIVE_ENTRIES
                or sum(entry.file_size for entry in entries) > MAX_EXPANDED_BYTES):
            raise GuardError("表格解压内容过大，请只保留要导入的人员与额度。")
        if len({entry.filename for entry in entries}) != len(entries):
            raise GuardError("表格内部存在重复文件，请用 Excel/WPS 另存为 .xlsx 后重试。")
    return data


def _select_sheet(workbook):
    candidates = []
    malformed_header = False
    for sheet in workbook.worksheets:
        # Editors can retain huge used-range hints after clearing cells.
        sheet.reset_dimensions()
        with closing(sheet.iter_rows(max_row=1)) as rows:
            header = next(rows, ())
        labels = [cell.value.strip() if isinstance(cell.value, str) else cell.value
                  for cell in header]
        counts = [labels.count(label) for label in HEADERS]
        if counts == [1, 1]:
            candidates.append((sheet, tuple(labels.index(label) for label in HEADERS)))
        elif any(counts):
            malformed_header = True
    if len(candidates) > 1:
        raise GuardError("多个工作表都含有人员额度表头，请只保留一份待导入表格。")
    if not candidates:
        prefix = "第 1 行表头重复或缺列。" if malformed_header else "未找到人员额度表头。"
        raise GuardError(prefix + "首行必须包含“API名/人员名”和“个人金额（元）”两列。")
    return candidates[0]


def _cell_value(row, index):
    return row[index].value if index < len(row) else None


def _read_rows(sheet, cached_sheet, columns, *, allow_unassigned=False) -> dict[int, Person]:
    cached_sheet.reset_dimensions()
    people, name_rows = {}, {}
    scanned_cells = 0
    with closing(sheet.iter_rows()) as rows, closing(cached_sheet.iter_rows()) as cached_rows:
        for number, (row, cached_row) in enumerate(zip_longest(rows, cached_rows, fillvalue=()), 1):
            scanned_cells += max(len(row), len(cached_row))
            if number > MAX_ROWS or scanned_cells > MAX_SCANNED_CELLS:
                raise GuardError("表格范围过大，最多 20000 行。请清除多余的空白格式后重试。")
            if any(not _blank(cell.value) for i, cell in enumerate(row) if i not in columns):
                raise GuardError(f"第 {number} 行：规定的两列之外还有内容，请移到其他工作表。")
            if number == 1 or all(_blank(cell.value) for cell in row):
                continue
            name_value, amount_value = (_cell_value(row, i) for i in columns)
            try:
                for index in columns:
                    cell = row[index] if index < len(row) else None
                    if cell is not None and cell.data_type == "e":
                        raise GuardError("包含 Excel 错误值，请修正后重新导入。")
                    if cell is not None and cell.data_type == "f":
                        if index == columns[0]:
                            raise GuardError("API 名称请粘贴为文本，不要使用公式。")
                        cached = cached_row[index] if index < len(cached_row) else None
                        if (cached is None or cached.data_type != "n"
                                or cached.value is None or isinstance(cached.value, bool)):
                            raise GuardError("金额公式没有可读取的数值结果，请在 Excel/WPS 中重新计算并保存，或粘贴为数值。")
                        amount_value = cached.value
                name = clean_name(name_value)
                amount = money(amount_value, allow_skip=True)
                if not name and amount != -1 and not allow_unassigned:
                    raise GuardError("金额为 0 或正数时必须填写 API 名称。")
                if name and name in name_rows:
                    raise GuardError(f"API 名称与第 {name_rows[name]} 行重复，请合并或更正。")
                if name:
                    name_rows[name] = number
                people[number] = Person(name, amount)
            except GuardError as exc:
                raise GuardError(f"第 {number} 行：{exc}") from exc
    return people


def _elements(parent, local_name):
    return (child for child in parent.childNodes if child.namespaceURI == SHEET_MAIN_NS
            and child.localName == local_name)


def _insert(parent, name, before=None):
    qualified = f"{parent.prefix}:{name}" if parent.prefix else name
    element = parent.ownerDocument.createElementNS(SHEET_MAIN_NS, qualified)
    return parent.insertBefore(element, before)


def _write_values(row, number, changes):
    cells = {}
    column = 0
    for cell in _elements(row, "c"):
        address = cell.getAttribute("r")
        if address:
            column = column_index_from_string(coordinate_from_string(address)[0])
        else:
            column += 1
            cell.setAttribute("r", f"{get_column_letter(column)}{number}")
        cells[column] = cell
    for column, value in sorted(changes.items()):
        cell = cells.get(column)
        if cell is None:
            if not value:
                continue
            following = next((cells[index] for index in sorted(cells) if index > column),
                             next(_elements(row, "extLst"), None))
            cell = _insert(row, "c", following)
            cell.setAttribute("r", f"{get_column_letter(column)}{number}")
            cells[column] = cell
        for child in tuple(cell.childNodes):
            if child.namespaceURI == SHEET_MAIN_NS and child.localName in {"f", "v", "is"}:
                cell.removeChild(child).unlink()
        if cell.hasAttribute("t"):
            cell.removeAttribute("t")
        if value:
            cell.setAttribute("t", "inlineStr")
            inline = _insert(cell, "is", next(_elements(cell, "extLst"), None))
            _insert(inline, "t").appendChild(cell.ownerDocument.createTextNode(value))


@dataclass
class PeopleWorkbook:
    data: bytes
    sheet_path: str
    columns: tuple[int, int]  # One-based worksheet coordinates.
    rows: dict[int, Person]

    def write(self, path: Path, people: list[Person]):
        """Edit only managed cell values, retaining other OOXML package parts verbatim."""
        if people == list(self.rows.values()):
            path.write_bytes(self.data)
            return
        with ZipFile(BytesIO(self.data)) as original, ZipFile(path, "w") as target:
            target.comment = original.comment
            for entry in original.infolist():
                data = original.read(entry)
                if entry.filename == self.sheet_path:
                    with parseString(data) as document:
                        self._edit_sheet(document, people)
                        data = document.toxml(encoding="utf-8")
                target.writestr(entry, data)

    def _edit_sheet(self, document, people):
        sheet = document.documentElement
        sheet_data = next(_elements(sheet, "sheetData"))
        existing = {}
        number = 0
        for row in _elements(sheet_data, "row"):
            number = int(row.getAttribute("r") or (number + 1))
            existing[number] = row
            if not row.hasAttribute("r"):
                row.setAttribute("r", str(number))
        positions = list(self.rows)
        last = positions[-1] if positions else 1
        positions.extend(range(last + 1, last + 1 + max(0, len(people) - len(positions))))
        # Sparse worksheets can have formatted rows far below the roster. Keep
        # those positions, blank separators, and existing per-cell metadata.
        following = iter(existing.items())
        next_row = next(following, None)
        for number, person in zip_longest(positions, people):
            previous = self.rows.get(number)
            if person == previous:
                continue
            row = existing.get(number)
            if row is None:
                while next_row is not None and next_row[0] < number:
                    next_row = next(following, None)
                row = _insert(sheet_data, "row", next_row[1] if next_row else None)
                row.setAttribute("r", str(number))
            changes = {}
            if not person or not previous or person.name != previous.name:
                changes[self.columns[0]] = person.name if person else None
            if not person or not previous or person.amount != previous.amount:
                # Numeric text preserves precision beyond Excel's 15 digits.
                changes[self.columns[1]] = str(person.amount) if person else None
            _write_values(row, number, changes)
        dimension = next(_elements(sheet, "dimension"), None)
        if dimension is not None and positions:
            left, top, right, bottom = range_boundaries(dimension.getAttribute("ref"))
            if positions[-1] > bottom or max(self.columns) > right:
                right, bottom = max(right, *self.columns), max(bottom, positions[-1])
                dimension.setAttribute("ref", f"{get_column_letter(left)}{top}:{get_column_letter(right)}{bottom}")


def read_people_snapshot(path: str | Path, *, allow_unassigned=False) -> PeopleWorkbook:
    """Read a bounded, immutable file snapshot and locate the managed cells."""
    try:
        if type(allow_unassigned) is not bool:
            raise GuardError("待填写行选项必须是明确的开关。")
        source = Path(path)
        if source.suffix.lower() != ".xlsx":
            raise GuardError("请选择 .xlsx 文件。旧版 .xls 请先用 Excel/WPS 另存为 .xlsx。")
        data = _read_package(source)
        with ExitStack() as stack:
            workbook = load_workbook(BytesIO(data), read_only=True, data_only=False, keep_links=False)
            stack.callback(workbook.close)
            sheet, columns = _select_sheet(workbook)
            cached = load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
            stack.callback(cached.close)
            rows = _read_rows(sheet, cached[sheet.title], columns, allow_unassigned=allow_unassigned)
            return PeopleWorkbook(data, sheet._worksheet_path, tuple(i + 1 for i in columns), rows)
    except GuardError:
        raise
    except PermissionError as exc:
        raise GuardError("表格暂时无法读取，请先在 Excel/WPS 中保存并关闭，再重试。") from exc
    except Exception as exc:
        raise GuardError("表格无法读取，请确认是完整保存的 .xlsx 文件。") from exc


def read_people_workbook(path: str | Path, *, allow_unassigned=False) -> list[Person]:
    """Read literal names and numeric amounts (including saved numeric formula caches)."""
    return list(read_people_snapshot(path, allow_unassigned=allow_unassigned).rows.values())
