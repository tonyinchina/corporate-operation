from contextlib import suppress
from io import BytesIO
import json
from pathlib import Path, PurePosixPath
import re
from tempfile import NamedTemporaryFile
from threading import Lock

from PIL import Image, ImageOps, UnidentifiedImageError

from .equipment_db import EquipmentError

try:
    from pillow_heif import register_heif_opener
except ImportError:  # HEIC 支持为可选
    pass
else:
    register_heif_opener()


DEFAULT_PHOTO_LABELS = ("外部", "内部", "电压", "定位1", "定位2", "全摄")
MAX_IMAGE_SIZE = 20 * 1024 * 1024
MAX_LABEL_LENGTH = 20
JPEG_QUALITY = 90
UNSAFE_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f\s]+')
SELECTION_LOCK = Lock()
REPAIR_VOUCHER_DIR = "repairs"
REPAIR_VOUCHER_PREFIX = "repairs_voucher"


def safe_name(text: str, fallback: str) -> str:
    return UNSAFE_NAME.sub("-", text or "").strip(".-") or fallback


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False) as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    Path(stream.name).replace(path)


def load_selection(cache: Path, key: str, defaults: tuple[str, ...], new_value: str | None = None) -> list[str]:
    """读取 cache 中 key 对应的下拉选项；缺少时按默认值创建，new_value 会追加保存。"""
    with SELECTION_LOCK:
        try:
            stored = json.loads(cache.read_text(encoding="utf-8"))
        except FileNotFoundError:
            stored = None
        if stored is not None and not isinstance(stored, dict):
            raise EquipmentError(f"{cache.name} 必须是 JSON 对象。")
        options = (stored or {}).get(key, list(defaults))
        if not isinstance(options, list) or any(not isinstance(option, str) or not option.strip() for option in options):
            raise EquipmentError(f"{cache.name} 中的 {key} 必须是由非空字符串组成的数组。")
        options = list(dict.fromkeys(option.strip() for option in options))
        if new_value is not None and new_value not in options:
            options.append(new_value)
        data = dict(stored or {}, **{key: options})
        if data != stored:
            write_json(cache, data)
        return options


def load_photo_labels(cache: Path, new_label: str | None = None) -> list[str]:
    return load_selection(cache, "photo_label", DEFAULT_PHOTO_LABELS, new_label)


def load_customers(cache: Path, new_customer: str | None = None) -> list[str]:
    return load_selection(cache, "customer", (), new_customer)


def clean_label(text: str) -> str:
    label = (text or "").strip()
    if not label:
        raise EquipmentError("请为每组图片选择或新建标签。")
    if len(label) > MAX_LABEL_LENGTH:
        raise EquipmentError(f"图片标签不能超过 {MAX_LABEL_LENGTH} 个字符。")
    if UNSAFE_NAME.search(label) or label.strip(".") != label:
        raise EquipmentError(f"图片标签“{label}”不能包含空格、斜杠或 \\ : * ? \" < > | 等字符。")
    return label


def read_upload(file, limit: int = MAX_IMAGE_SIZE) -> bytes:
    data = file.stream.read(limit + 1)
    if len(data) > limit:
        raise EquipmentError(f"{file.filename} 超过 {limit // 1024 // 1024} MB。")
    if not data:
        raise EquipmentError(f"{file.filename} 是空文件。")
    return data


def convert_to_jpeg(data: bytes, target: Path, name: str) -> None:
    temporary = target.with_name(f".{target.name}.tmp")
    try:
        with Image.open(BytesIO(data)) as source:
            image = ImageOps.exif_transpose(source)
            if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
                rgba = image.convert("RGBA")
                image = Image.new("RGB", rgba.size, "white")
                image.paste(rgba, mask=rgba.getchannel("A"))
            else:
                image = image.convert("RGB")
            image.save(temporary, "JPEG", quality=JPEG_QUALITY, optimize=True)
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as error:
        temporary.unlink(missing_ok=True)
        raise EquipmentError(f"{name} 不是可识别的图片。") from error
    temporary.replace(target)


def unique_path(root: Path, folder: str, stem: str, suffix: str, taken: set[str], reusable: str = "") -> str:
    """reusable 是即将被替换的旧文件，可直接复用其文件名。"""
    for index in range(1, 1000):
        name = f"{stem}{'' if index == 1 else f'_{index}'}{suffix}"
        relative = str(PurePosixPath(folder, name))
        if relative == reusable or (relative not in taken and not (root / relative).exists()):
            taken.add(relative)
            return relative
    raise EquipmentError(f"{stem} 同名文件过多。")


def save_inspection_photo(root: Path, period: str, plate: str, label: str, day: str, file, taken: set[str]) -> str:
    """保存为 {季度}/{车牌号}_{标签}_{yyyymmdd}.jpg，返回相对 root 的路径。"""
    data = read_upload(file)
    stem = f"{safe_name(plate, '无车牌')}_{label}_{day.replace('-', '')}"
    relative = unique_path(root, period, stem, ".jpg", taken)
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        convert_to_jpeg(data, target, file.filename)
    except EquipmentError:
        taken.discard(relative)
        raise
    return relative


def save_repair_voucher(root: Path, day: str, data: bytes, name: str, replacing: str = "") -> str:
    """签字回传工单保存为 repairs/repairs_voucher_{yyyymmdd}.pdf|jpg：PDF 原样保存，图片转为 JPG。"""
    stem = f"{REPAIR_VOUCHER_PREFIX}_{day.replace('-', '')}"
    suffix = ".pdf" if data.startswith(b"%PDF-") else ".jpg"
    relative = unique_path(root, REPAIR_VOUCHER_DIR, stem, suffix, set(), replacing)
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    if suffix == ".jpg":
        convert_to_jpeg(data, target, name)
        return relative
    temporary = target.with_name(f".{target.name}.tmp")
    temporary.write_bytes(data)
    temporary.replace(target)
    return relative


def rename_repair_voucher(root: Path, relative: str, day: str) -> str:
    """签收时间复核修改后，把归档件改名为 repairs_voucher_{新日期}，日期未变时返回原路径。"""
    current = PurePosixPath(relative)
    stem = f"{REPAIR_VOUCHER_PREFIX}_{day.replace('-', '')}"
    if re.fullmatch(rf"{re.escape(stem)}(_\d+)?", current.stem):
        return relative
    renamed = unique_path(root, REPAIR_VOUCHER_DIR, stem, current.suffix, set())
    resolve(root, relative).replace(root / renamed)
    return renamed


def resolve(root: Path, relative: str) -> Path:
    path = (root / relative).resolve()
    if not relative or not path.is_relative_to(root.resolve()):
        raise EquipmentError("文件路径无效。")
    return path


def remove_file(root: Path, relative: str) -> None:
    with suppress(OSError, EquipmentError):
        resolve(root, relative).unlink()
