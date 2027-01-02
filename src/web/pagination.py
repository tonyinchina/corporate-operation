from flask import abort, request


DEFAULT_PAGE_SIZE = 20
PAGE_SIZES = (10, DEFAULT_PAGE_SIZE, 50, 100)


def pagination_args(label: str) -> tuple[int, int]:
    page = request.args.get("page", type=int) if "page" in request.args else 1
    page_size = request.args.get("page_size", type=int) if "page_size" in request.args else DEFAULT_PAGE_SIZE
    if page is None or page < 1:
        abort(400, description=f"{label}列表页码无效。")
    if page_size is None or page_size not in PAGE_SIZES:
        abort(400, description=f"{label}列表每页条数无效。")
    return page, page_size


def last_page(total: int, page_size: int) -> int:
    return max(1, (total + page_size - 1) // page_size)
