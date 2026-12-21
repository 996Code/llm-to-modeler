"""最小多页 PDF 生成器(手写 PDF 语法)——给 e2e 用。

为什么不用第三方库:本仓 venv 只有 pypdf(读),没有 reportlab/fpdf/weasyprint
(写)。pypdf 能新建空白页但**不能画字**(需 reportlab 画 content stream)。
所以这里手写最小 PDF:Type1 Helvetica + Latin-1 文本,够撑起"多页 + 每页
一行重复水印"的解析层用例(不涉及中文——中文要 CID 字体,超出本用例需要)。

中文走另一条:Type0 + 预定义 CMap(UniGB-UCS2-H)+ STSong-Light 非嵌入
字体,文本按 UTF-16BE 十六进制串写——pypdf 的 extract_text 能正常抽出
(2026-12-22 本机实测通过)。e2e 用例需要中文正文(抽取要出实体、连边
才建得起来),所以 CJK 模式是必需项,不是装饰。

保留为独立模块:e2e 脚本不内联 PDF 字节串,便于单独跑与复核。
"""
import io
from typing import List, Sequence

from pypdf import PdfReader


def _esc(s: str) -> str:
    """PDF 字面串转义(仅 Latin-1 可编字符)。"""
    out = []
    for ch in s:
        if ch in "\\()":
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


def make_text_pdf(pages: Sequence[Sequence[str]]) -> bytes:
    """pages=[[每页行...], ...] → PDF 字节流(每页一行一段,行距 20pt)。"""
    n_pages = len(pages)
    if n_pages < 1:
        raise ValueError("至少一页")

    kids = " ".join(f"{4 + i} 0 R" for i in range(n_pages))
    objs = {
        1: "<< /Type /Catalog /Pages 2 0 R >>",
        2: f"<< /Type /Pages /Kids [{kids}] /Count {n_pages} >>",
        3: "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    }
    content_id = 4 + n_pages
    for i, lines in enumerate(pages):
        page_id = 4 + i
        objs[page_id] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>"
        )
        body = ["BT", "/F1 12 Tf", "50 800 Td"]
        for j, ln in enumerate(lines):
            if j:
                body.append("0 -20 Td")
            body.append(f"({_esc(ln)}) Tj")
        body.append("ET")
        stream = "\n".join(body).encode("latin-1", "replace")
        objs[content_id] = (
            f"<< /Length {len(stream)} >>\nstream\n".encode("latin-1")
            + stream
            + b"\nendstream"
        )
        content_id += 1

    return _assemble(objs)


def make_cjk_pdf(pages: Sequence[str]) -> bytes:
    """中文多页 PDF:Type0 + 预定义 CMap(UniGB-UCS2-H)+ STSong-Light。

    每页一段文本(pages[i] 是该页整段文字,内部换行用 \\n)。
    非嵌入字体(standard CJK font),pypdf 的 extract_text 能正确还原
    (2026-12-22 本机实测:中文页抽出 '第一章 概述\\n压力表 强制检定')。

    对象号用分配器发号,不写死:页对象与内容流对象必须互不重叠(初版
    页对象从 4 连号、字体占了 5、内容流又从 6 起算 → 5/6/7 三处撞号,
    汇编时后写覆盖先写,前两页正文整页丢失)。
    """
    n = len(pages)
    if n < 1:
        raise ValueError("至少一页")

    objs = {}
    counter = [0]

    def alloc() -> int:
        counter[0] += 1
        return counter[0]

    catalog_id, pages_id, font_id = alloc(), alloc(), alloc()
    objs[catalog_id] = "<< /Type /Catalog /Pages %d 0 R >>" % pages_id
    objs[pages_id] = "<< /Type /Pages /Kids [] /Count 0 >>"  # Kids 后填
    objs[font_id] = (
        "<< /Type /Font /Subtype /Type0 /BaseFont /STSong-Light "
        "/Encoding /UniGB-UCS2-H /DescendantFonts [%d 0 R] >>" % (font_id + 1)
    )
    cid_font_id = alloc()
    objs[cid_font_id] = (
        "<< /Type /Font /Subtype /CIDFontType0 /BaseFont /STSong-Light "
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (GB1) /Supplement 2 >> "
        "/DW 1000 >>"
    )

    page_ids = []
    for text in pages:
        page_id, content_id = alloc(), alloc()
        page_ids.append(page_id)
        objs[page_id] = (
            "<< /Type /Page /Parent %d 0 R /MediaBox [0 0 595 842] "
            "/Resources << /Font << /F1 %d 0 R >> >> /Contents %d 0 R >>"
            % (pages_id, font_id, content_id)
        )
        hexs = text.encode("utf-16-be").hex().upper()
        stream = f"BT\n/F1 12 Tf\n50 800 Td\n<{hexs}> Tj\nET\n".encode("latin-1")
        objs[content_id] = (
            f"<< /Length {len(stream)} >>\nstream\n".encode("latin-1")
            + stream
            + b"\nendstream"
        )
    objs[pages_id] = "<< /Type /Pages /Kids [%s] /Count %d >>" % (
        " ".join(f"{pid} 0 R" for pid in page_ids), n)
    return _assemble(objs)


def _assemble(objs: dict) -> bytes:
    """对象表 → PDF 字节流(xref 表 + trailer)。

    Root 从对象表里按 /Type /Catalog 找,不写死 1——对象号由分配器发,
    写死会在改发号策略时静默指向错对象(PDFium 直接报 Data format error)。
    """
    root_id = next(
        (num for num, v in objs.items()
         if isinstance(v, str) and "/Type /Catalog" in v),
        1)
    out = bytearray(b"%PDF-1.5\n")
    offsets = {}
    for num in sorted(objs):
        offsets[num] = len(out)
        out += f"{num} 0 obj\n".encode("latin-1")
        value = objs[num]
        out += value if isinstance(value, bytes) else value.encode("latin-1")
        out += b"\nendobj\n"
    xref_pos = len(out)
    size = max(objs) + 1
    out += f"xref\n0 {size}\n".encode("latin-1")
    out += b"0000000000 65535 f \n"
    for num in range(1, size):
        out += ("%010d 00000 n \n" % offsets.get(num, 0)).encode("latin-1")
    out += (
        f"trailer\n<< /Size {size} /Root {root_id} 0 R >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n"
    ).encode("latin-1")
    return bytes(out)


def page_texts(data: bytes) -> List[str]:
    """回读:取每页文字层(自检生成器是否真的写进去了)。"""
    reader = PdfReader(io.BytesIO(data))
    return [(p.extract_text() or "") for p in reader.pages]


if __name__ == "__main__":
    pages = [
        ["Chapter One", "unique body text alpha 1", "WM-LINE-STRIP-ME"],
        ["Chapter Two", "unique body text beta 2", "WM-LINE-STRIP-ME"],
        ["Chapter Three", "unique body text gamma 3", "WM-LINE-STRIP-ME"],
        ["Chapter Four", "unique body text delta 4", "WM-LINE-STRIP-ME"],
    ]
    data = make_text_pdf(pages)
    print("bytes:", len(data))
    for i, t in enumerate(page_texts(data)):
        print(i, repr(t))
    print("--- cjk ---")
    cjk = make_cjk_pdf(["第一章 概述\n压力表 强制检定", "第二章 范围\n扭矩扳手 校准"])
    for i, t in enumerate(page_texts(cjk)):
        print(i, repr(t))
