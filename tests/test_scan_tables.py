import cv2
import numpy as np

from backend.parsing.scan_tables import fill, ruled_cells, to_grid


def drawn_table():
    """白底黑线：3 行 3 列，首列第 2、3 行合并；格内画几笔模拟文字竖笔画。"""
    image = np.full((400, 600), 255, np.uint8)
    xs, ys = [20, 200, 400, 580], [20, 120, 250, 380]
    for y in ys:
        cv2.line(image, (xs[0], y), (xs[-1], y), 0, 2)
    for x in xs:
        cv2.line(image, (x, ys[0]), (x, ys[-1]), 0, 2)
    cv2.line(image, (xs[0] + 1, ys[2]), (xs[1] - 1, ys[2]), 255, 4)  # 擦掉首列中间横线 → 合并
    for x in (260, 290, 450):  # 文字笔画：不顶到上下横线
        cv2.line(image, (x, 140), (x, 230), 0, 2)
    return image


def test_ruled_cells_follow_lines_and_merged_cells_not_text_strokes():
    cells = ruled_cells(drawn_table())
    shape = (max(c[1] for c in cells) + 1, max(c[3] for c in cells) + 1)
    assert shape == (3, 3) and len(cells) == 8
    merged, = [c for c in cells if c[1] > c[0]]
    assert merged[:4] == (1, 2, 0, 0)


def test_fill_orders_lines_top_down_and_grid_shares_merged_box():
    cells = [(0, 0, 0, 0, (0, 0, 100, 50)), (0, 0, 1, 1, (100, 0, 200, 50)),
             (1, 1, 0, 1, (0, 50, 200, 100))]
    chars = [(10, "序", 50, 10), (30, "号", 50, 30), (10, "5", 120, 20), (10, "0", 140, 20),
             (70, "合", 60, 70), (70, "并", 160, 70)]
    values, placed = fill(cells, chars)
    assert values == ["序号", "50", "合并"] and placed == set(range(len(chars)))
    grid = to_grid(cells, values, lambda box: box)
    assert grid[1][0]["bbox"] == grid[1][1]["bbox"] and grid[1][1]["value"] == "合并"
    assert grid[1][1]["source_column"] == 1


def test_fill_reports_chars_outside_cells():
    cells = [(0, 0, 0, 0, (0, 50, 100, 100))]
    chars = [(10, "表", 50, 10), (70, "值", 50, 70)]
    assert fill(cells, chars) == (["值"], {1})


class Layout:
    """版面模型结果的替身：boxes 为像素框，class_names 为对应类别。"""

    def __init__(self, *regions):
        self.boxes = [box for box, _ in regions]
        self.class_names = [label for _, label in regions]


def ocr_line(text, x0, y0, x1, y1):
    return {"text": text, "boxes": [None] * len(text),
            "polygon": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]}


def test_figure_lines_are_reported_but_table_judged_as_figure_stays_table():
    from backend.parsing.scan_tables import recognize_tables

    page = np.full((900, 700, 3), 255, np.uint8)
    table = drawn_table()  # 400×600 的有框线表格，放在页面下部
    page[480:880, 50:650] = cv2.cvtColor(table, cv2.COLOR_GRAY2RGB)
    lines = [ocr_line("附件：院收款微信二维码", 50, 20, 400, 50),
             ocr_line("推荐使用微信支付", 100, 120, 400, 150),   # 照片里的字
             ocr_line("工联院", 200, 300, 300, 330)]
    cells = [("项目", 80, 510), ("标准", 280, 510), ("备注", 480, 510),
             ("住宿", 80, 650), ("400元", 280, 650), ("一类", 480, 650),
             ("伙食", 280, 790), ("100元", 480, 790)]
    lines += [ocr_line(text, x, y, x + 60, y + 30) for text, x, y in cells]
    found = Layout(((90, 100, 500, 420), "figure"),
                   ((60, 490, 640, 870), "figure"))  # 版面模型把有框线的表格误判成图片
    calls = []

    def structure(image):  # 无框线的照片区域交给表格结构模型：认不出单元格
        calls.append(image.shape)
        return type("Output", (), {"cell_bboxes": [], "logic_points": []})()

    tables, figures = recognize_tables(page, lines, found, structure, lambda box: box)
    assert len(calls) == 1  # 照片区域先按表格试过一遍
    assert figures == [1, 2]  # 只有照片里的字；表格外的附件标题照常作正文
    table, = tables
    assert table["grid"][1][1]["value"] == "400元"
    assert set(table["line_ids"]) == set(range(3, 11))
    assert "pixel_box" not in table
