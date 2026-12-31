import unittest

from PIL import Image, ImageDraw

from src.sr_equipment.voucher_ocr import BOX_OFFSETS, Cell, VoucherResult, parse_cells, parse_signed_on, recognize_voucher


UNIT = 0.0162


def label(text, x, y):
    return Cell(text, x, y, x + len(text) * UNIT)


def page_with_boxes(rows):
    """rows: [(label cell, 被勾选的框序号)]，按版式位置画出两个勾选框并在指定框内打勾。"""
    image = Image.new("L", (1000, 1400), 255)
    draw = ImageDraw.Draw(image)
    unit = UNIT * image.width
    for row, ticked in rows:
        for index, offset in enumerate(BOX_OFFSETS):
            center_x, center_y = row.x * image.width + offset * unit, row.y * image.height
            box = (round(center_x - 4), round(center_y - 4), round(center_x + 4), round(center_y + 4))
            draw.rectangle(box, outline=0)
            if index == ticked:
                draw.line((box[0] + 2, box[1] + 4, box[0] + 4, box[3] - 2, box[2] - 1, box[1] - 6), fill=0, width=2)
    return image


class VoucherOcrTests(unittest.TestCase):
    def test_reads_ticked_boxes_and_text_rows(self):
        works = label("设备是否正常使用", 0.1, 0.5)
        issue = label("是否有遗留问题", 0.1, 0.55)
        cells = [
            Cell("工单号 WX20240801-01", 0.6, 0.1, 0.9), label("序列号", 0.1, 0.2), Cell("HP809E2201000691", 0.3, 0.2, 0.5),
            works, issue, label("如有：", 0.3, 0.6), Cell("偶发重启", 0.35, 0.6, 0.45),
            label("签收人：", 0.1, 0.7), Cell("张三", 0.25, 0.7, 0.3), label("签收时间：", 0.5, 0.7),
        ]
        result = VoucherResult()
        parse_cells(cells, page_with_boxes([(works, 0), (issue, 1)]), result)
        self.assertEqual((result.order_no, result.serial_no), ("WX20240801-01", "HP809E2201000691"))
        self.assertEqual(result.values, {
            "works_normally": "是", "has_issue": "有", "remaining_issue": "偶发重启", "signer": "张三",
        })

    def test_unticked_or_double_ticked_rows_are_left_for_manual_entry(self):
        works = label("设备是否正常使用", 0.1, 0.5)
        result = VoucherResult()
        parse_cells([works], page_with_boxes([(works, None)]), result)
        self.assertEqual(result.values, {})

    def test_signed_on_keeps_plausible_date_or_infers_year(self):
        result = VoucherResult()
        parse_signed_on([label("签收时间：2024年9月11日", 0.5, 0.7)], None, result, "2024-08-01", "2025-01-01")
        self.assertEqual((result.values, result.notes), ({"signed_on": "2024-09-11"}, []))

        result = VoucherResult()
        parse_signed_on([label("签收时间：2029.9.11", 0.5, 0.7)], None, result, "2024-08-01", "2025-01-01")
        self.assertEqual(result.values, {"signed_on": "2024-09-11"})
        self.assertIn("已按报修时间推断为 2024-09-11", result.notes[0])

        result = VoucherResult()
        parse_signed_on([label("签收时间：2024.7.1", 0.5, 0.7)], None, result, "2024-08-01", "2025-01-01")
        self.assertEqual(result.values, {})
        self.assertIn("不在合理范围内", result.notes[0])

    def test_unreadable_upload_becomes_note(self):
        result = recognize_voucher(b"not a document")
        self.assertEqual(result.values, {})
        self.assertIn("请人工填写", result.notes[0])


if __name__ == "__main__":
    unittest.main()
