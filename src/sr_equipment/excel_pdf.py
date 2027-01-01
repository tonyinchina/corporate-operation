"""调用本机 Microsoft Excel（macOS）把 xlsx 转为 PDF，保留模板中的复选框与版式。"""
from pathlib import Path
import subprocess
import sys
from threading import Lock
from uuid import uuid4

from .equipment_db import EquipmentError


# Excel 运行在沙盒中，只能读写自身容器目录
EXCEL_TEMP = Path.home() / "Library/Containers/com.microsoft.Excel/Data/tmp"
TIMEOUT_SECONDS = 90
CONVERT_SCRIPT = """
on run argv
  set sourceFile to (POSIX file (item 1 of argv)) as text
  set targetFile to (POSIX file (item 2 of argv)) as text
  tell application "Microsoft Excel"
    set wb to open workbook workbook file name sourceFile
    try
      save workbook as wb filename targetFile file format PDF file format
    on error errorText
      close wb saving no
      error errorText
    end try
    close wb saving no
  end tell
end run
"""
CONVERT_LOCK = Lock()


def xlsx_to_pdf(data: bytes) -> bytes:
    if sys.platform != "darwin":
        raise EquipmentError("导出 PDF 需要在安装了 Microsoft Excel 的 macOS 上运行，请改为导出 Excel。")
    stem = f"repair-order-{uuid4().hex}"
    source, target = EXCEL_TEMP / f"{stem}.xlsx", EXCEL_TEMP / f"{stem}.pdf"
    with CONVERT_LOCK:
        try:
            EXCEL_TEMP.mkdir(parents=True, exist_ok=True)
            source.write_bytes(data)
            result = subprocess.run(
                ["osascript", "-e", CONVERT_SCRIPT, str(source), str(target)],
                capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=False,
            )
            if result.returncode != 0 or not target.is_file():
                detail = result.stderr.strip() or "未生成 PDF 文件"
                raise EquipmentError(f"Excel 转换 PDF 失败：{detail}。请确认已安装 Microsoft Excel 并允许自动化控制。")
            return target.read_bytes()
        except subprocess.TimeoutExpired:
            raise EquipmentError("Excel 转换 PDF 超时，请关闭 Excel 中的弹窗后重试。") from None
        except OSError as error:
            raise EquipmentError(f"无法调用 Excel 转换 PDF：{error}") from error
        finally:
            source.unlink(missing_ok=True)
            target.unlink(missing_ok=True)
