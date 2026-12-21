"""文档解析与结构感知切块 —— SDK 通用文档设施。

【模块定位】
从 knowledge_graph 插件下沉的纯文档能力:文件字节 → 纯文本 → 结构感知
切块。零领域知识——不认识知识库/图谱/向量,输出只有 seq/text/char_count
纯文本结构,任何需要"解析文档再处理"的插件(知识图谱/RAG/报表语料
入库…)都可复用。

【支持格式】md/txt(UTF-8/GBK/BOM/宽字符容错解码)、pdf(pypdf,无文字层
的扫描页自动 OCR 兜底)、docx(python-docx,标题层级还原为 # 前缀)。
驱动库延迟 import——不装 pypdf/python-docx 的环境仍可用 md/txt 能力;
OCR 兜底(pypdfium2+rapidocr)同为可选依赖,未安装时保持纯文字层行为。

【安全边界】
- 扩展名白名单(ALLOWED_EXTENSIONS)+ 解析失败抛 ValueError(调用方
  上传预检当场拒绝);
- _decode_text 对 UTF-16/乱码做探测拒收,不让垃圾文本流入下游;
- 出口统一剥离 C0 控制字符与孤立代理对:坏字体映射会把字形映到
  控制码点或只吐出 UTF-16 代理对的一半(JJF 京 3024-2023 实测:
  均值符号 X̄ 被提取成 X\x00,另有孤立 \\ud835)——前者 PG 拒收,
  后者无法 UTF-8 编码,进库/进 LLM/进检索全是祸患。
"""
import io
import logging
import os
import re
import threading
import unicodedata
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

# 扩展名白名单(上传校验与解析分发共用)
ALLOWED_EXTENSIONS = {".md", ".markdown", ".txt", ".pdf", ".docx"}

MIME_BY_EXT = {
    ".md": "text/markdown", ".markdown": "text/markdown",
    ".txt": "text/plain", ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}

# 分页符和垂直制表符保留为分隔空白,避免相邻正文粘连。
_CTRL_RE = re.compile(r"[\x00-\x08\x0e-\x1f\x7f]")
_TEXT_SEPARATORS = str.maketrans({"\x0b": "\n", "\x0c": "\n"})

# UTF-16 代理对区间:坏 CMap 常只吐出代理对的一半(孤立代理)——无法
# UTF-8 编码,psycopg 写入时直接抛 UnicodeEncodeError
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")

# 文字层垃圾占比超过该值的页视为"文字层不可信",交 OCR 从图像重识别;
# 低于它只剥离坏字符保留文字层——整页重 OCR 等于拿 99% 的好文本去赌
# 识别质量(实测坏字体映射页密度仅 0.4%,全文档 5700 字符只有 4 个)
_CTRL_GARBAGE_RATIO = 0.02

# 反爬字模字体(标准公开系统下载的 PDF):ToUnicode 映射缺失/错乱,
# pypdf 吐出 /Gxx 字形名序列——页面渲染正常但文字层全是假码(实测此类
# 文档真中文占比不足 2%,LLM 抽取出近零实体)。与 _CTRL_RE 同一哲学:
# 占比超过该值的页文字层不可信交 OCR 重识别,低于它只剥离假码保留
# 文字层。阈值远低于实测密度(0.64+),给普通文档留足余量。
_GLYPH_CODE_RE = re.compile(r"/G[0-9A-Fa-f]{2}")
_GLYPH_GARBAGE_RATIO = 0.10

# untrusted 页(文字层=假码)的 OCR 替换门槛:识别出这么多字即认定页面
# 图像可读,直接替换——封面/目录页本来就只有一两百字,不能拿长度比
_UNTRUSTED_MIN_CHARS = 20

# 短文字层页的扫描件判定:单张图片对象覆盖版面比例达到该值才算
# "整页图"(扫描页/位图图表页);向量图与普通排版页不含这种对象
_SCAN_IMAGE_COVERAGE = 0.6

# VL 分层升级质量门:rapidocr 产出过门才保留,不过门的页按页升级
# 多模态大模型转录(page_ocr 注入,未注入=功能关闭)。门判据全数据驱动:
# ①不可信页(反爬假码)rapidocr 没过替换闸(原文字层仍垃圾);
# ②产出过短(候选页有内容,识别近乎空——密表格/图形 det 漏检);
# ③不可信页 CJK 占比过低(OCR 仍读不出正文)。纯英文扫描页会走 ③,
# 升级后 VL 转录英文同样成立,只是成本项。
_VL_ESCALATE_MIN_CHARS = 30
_VL_ESCALATE_MIN_CJK = 0.05
_CJK_RE = re.compile("[一-鿿]")

_HEADING_RE = re.compile(r"^(#{1,6})\s+")

# 纯标题缓冲(目录区)被正文到达触发结算的最小长度:低于此值的标题串
# (如单独一行"目录")不值得独立成块,并入后续正文
_HEADING_FLUSH_MIN = 40

# 通用章节标题(纯文本书籍的软边界):"第一章 xxx"/"第 12 节"/"序章"/"尾声"等。
# 约束:标题行须短(<40 字)且行首允许全角空格缩进——正文里"第二天"这类
# 普通叙述不会被误判(不带"章/节/卷/部"量词单位)。
_CHAPTER_RE = re.compile(
    r"^[\s\u3000]*(第[一二三四五六七八九十百千零〇\d]{1,7}[章節节卷部回])"
    r"([\s\u3000]+\S[^。!?!?\n]{0,29})?$"
)
_SPECIAL_CHAPTER_RE = re.compile(
    r"^[\s\u3000]*(序章|序言|楔子|前言|引子|尾声|後記|后记|番外|主目录|目录|正文|附录)"
    r"([\s\u3000:.:]\S.{0,30})?$")


def _strip_recurring_lines(texts: List[str]) -> tuple:
    """全册重复行剥离:水印串烙进**真实文字层**的件——正文页文字层
    正常但每页混入 1-2 行水印(如"XX研究院 内部收藏"及其碎裂变体),
    OCR 阈值救不了(页文字层远超阈值,页也非整页图)。

    判据=行级频次,纯数据驱动:同一行(压空白,前 60 字)出现在
    ≥ max(4, 1/3 页数) 页 且压缩后 ≤40 字 → 判为运行水印/页眉页脚,
    整册剥离。归属不受影响:标准号等身份信息在首页标题/文件名/摘要块,
    片段头有 docName 前缀。<4 页文档频次无意义不剥。碎裂水印(拆成两行
    的变体)各自独立成频次通道,同样被覆盖。

    Returns: (剥离后的各页文本, 被剥离的行数)。
    """
    from collections import Counter

    if len(texts) < 4:
        return texts, 0
    freq: Counter = Counter()
    for t in texts:
        for key in {
            _recurring_key(l) for l in str(t or "").splitlines() if l.strip()
        }:
            if key:
                freq[key] += 1
    threshold = max(4, len(texts) // 3)
    recurring = {ln for ln, n in freq.items() if n >= threshold}
    if not recurring:
        return texts, 0
    out: List[str] = []
    stripped = 0
    for t in texts:
        kept = []
        for l in str(t or "").splitlines():
            if _recurring_key(l) in recurring:
                stripped += 1
                continue
            kept.append(l)
        out.append("\n".join(kept))
    return out, stripped


def _recurring_key(line: str) -> str:
    """重复行频次键:压空白;>40 字返回空(不参与剥离——重复的长行是
    正文级重复,留给跨库去重,不是页眉页脚)。"""
    key = re.sub(r"\s+", "", str(line))
    return key[:60] if 0 < len(key) <= 40 else ""


def _is_heading_line(stripped: str) -> bool:
    """是否为结构标题(markdown # 或通用章节标题)——切块软边界判定。"""
    if _HEADING_RE.match(stripped):
        return True
    if len(stripped) > 40:
        return False
    return bool(_CHAPTER_RE.match(stripped) or _SPECIAL_CHAPTER_RE.match(stripped))


def allowed_extension(filename: str) -> bool:
    name = (filename or "").lower()
    return any(name.endswith(ext) for ext in ALLOWED_EXTENSIONS)


def mime_for(filename: str) -> str:
    name = (filename or "").lower()
    for ext, mime in MIME_BY_EXT.items():
        if name.endswith(ext):
            return mime
    return "application/octet-stream"


# ── 解析:文件字节 → 纯文本 ─────────────────────────────────

def parse_to_text(filename: str, data: bytes, *, ocr: bool = True,
                  stats: Dict[str, int] = None,
                  on_ocr_progress=None,
                  ocr_engine: str = "rapidocr",
                  page_ocr=None,
                  ocr_workers: int = 0) -> str:
    """按扩展名解析文件为纯文本(无法解析抛 ValueError,由任务层记失败)。

    Args:
        ocr: PDF 无文字层页是否走 OCR 兜底。上传预检传 False——预检只
            验坏文件,OCR 秒级耗时留给导入任务(结果不丢弃,也不阻塞上传)。
        stats: 可选出参字典,调用方传入后填充 pages/ocrPages/ocrFilled/
            ocrEngine/ctrlStripped(任务日志据此告知用户扫描页识别情况、
            所用引擎与垃圾字符清洗量)。
        on_ocr_progress: 可选回调 (done, total),OCR 每完成一页调用一次
            (任务层用它刷新进度,让用户看到 OCR 在动而不是"卡死")。
        ocr_engine: 扫描页识别引擎。rapidocr(默认,本地 PP-OCR)/llm
            (调用方注入 page_ocr 回调接多模态大模型——SDK 零领域知识,
            不认识 LLM 客户端,只认"图片进文本出"的函数)。
        page_ocr: engine=llm 时的识别回调 (PIL.Image) -> str;rapidocr 引擎
            时作为 VL 分层升级回调(质量门不过的页按页升级多模态转录,
            未注入=功能关闭)。
        ocr_workers: rapidocr 引擎的页内并行 worker 数(0=auto,cpu//2
            封顶 8;只降不升——全局推理预算按整机核数封顶,任务层想
            给在线服务留余量时注入更小值)。llm 引擎忽略本参数。

    出口统一 NFKC 归一化(P2#12 坑位②):PDF 提取常带兼容字符
    (民法典实测出现康熙部首 ⼀/⼱ 而非规范字 一/巾),下游切块/
    实体抽取/全文检索按字面匹配,不归一则同一字两种形态永不相等。
    """
    name = (filename or "").lower()
    if name.endswith((".md", ".markdown", ".txt")):
        return _nfkc(_decode_text(data))
    if name.endswith(".pdf"):
        return _nfkc(_parse_pdf(data, ocr=ocr, stats=stats,
                               on_ocr_progress=on_ocr_progress,
                               ocr_engine=ocr_engine, page_ocr=page_ocr,
                               ocr_workers=ocr_workers))
    if name.endswith(".docx"):
        return _nfkc(_parse_docx(data))
    raise ValueError(f"不支持的文件类型: {filename}(支持 md/txt/pdf/docx)")


def _nfkc(text: str) -> str:
    """出口统一归一化:代理对修复 → NFKC → C0 剥离。

    不变量:出口文本可安全 UTF-8 编码且不含 C0 控制符。代理对修复放在
    NFKC 前——配对合并出的星面字符(数学斜体 𝑋)随后被 NFKC 折叠为
    ASCII 等价(X),下游检索按字面可命中。
    """
    if _SURROGATE_RE.search(text):
        text = _fix_surrogates(text)[0]
    return _CTRL_RE.sub("", unicodedata.normalize("NFKC", text)).translate(_TEXT_SEPARATORS)


def _fix_surrogates(text: str):
    """修复坏 CMap 吐出的 UTF-16 代理对:相邻高低配对合并为真实字符,
    孤立的(另一半丢失)剔除。

    Returns: (修复后文本, 剔除的孤立代理数)。
    """
    out = []
    dropped = 0
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ("\ud800" <= ch <= "\udbff" and i + 1 < n
                and "\udc00" <= text[i + 1] <= "\udfff"):
            out.append(chr(0x10000 + ((ord(ch) - 0xD800) << 10)
                           + (ord(text[i + 1]) - 0xDC00)))
            i += 2
        elif "\ud800" <= ch <= "\udfff":
            dropped += 1
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out), dropped


def _decode_text(data: bytes) -> str:
    """UTF-8 优先,失败回退 GBK(中文办公环境常见),再失败用 errors=replace。

    BOM/零字节探测:UTF-16/UTF-32 字节流常能"成功"通过 GBK 解码成含 NUL
    的乱码(不抛异常),这类垃圾进切块再进 LLM 就是一张废图谱——所以
    GBK 解出来后若含 NUL 或高占比替换符,按解码失败处理。
    """
    if data[:3] == b"\xef\xbb\xbf":
        return data[3:].decode("utf-8", errors="replace")
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")
    if data[:4] in (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff"):
        return data.decode("utf-32", errors="replace")
    if b"\x00" in data[:200]:
        # 无 BOM 但含零字节:未知宽字符编码,按 UTF-16 兜底再校验
        guess = data.decode("utf-16", errors="ignore")
        if guess and "\x00" not in guess:
            return guess
        raise ValueError("无法识别的文本编码(疑似宽字符/二进制内容)")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        try:
            text = data.decode("gbk")
            if "\x00" in text:
                raise ValueError("无法识别的文本编码(疑似宽字符/二进制内容)")
            return text
        except UnicodeDecodeError:
            fallback = data.decode("utf-8", errors="replace")
            # 替换符占比过高 = 实际上没解出来,别把乱码当文本
            if fallback.count("\ufffd") > len(fallback) * 0.05:
                raise ValueError("无法识别的文本编码")
            return fallback


def _parse_pdf(data: bytes, ocr: bool = True, stats: Dict[str, int] = None,
               on_ocr_progress=None, ocr_engine: str = "rapidocr",
               page_ocr=None, ocr_workers: int = 0) -> str:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    texts = []
    ctrl_stripped = 0        # 全文档剥离的垃圾字符数(stats 留痕给任务日志)
    garbage: List[int] = []  # 文字层垃圾占比高的页 → OCR 从图像重识别
    for i, page in enumerate(reader.pages):
        try:
            text = (page.extract_text() or "").strip()
        except Exception as e:  # 单页损坏不整体失败
            logger.warning(f"pdf 第 {i + 1} 页解析失败(跳过): {e}")
            text = ""
        n_ctrl = len(_CTRL_RE.findall(text))
        if n_ctrl:
            ctrl_stripped += n_ctrl
            if n_ctrl / max(len(text), 1) > _CTRL_GARBAGE_RATIO:
                garbage.append(i)
            text = _CTRL_RE.sub("", text)
        # 反爬字模假码(/Gxx 字形名序列):页面渲染正常但文字层全是假码,
        # 抽取近零产出——密度超线判不可信交 OCR 重识别,低于线只剥离保留。
        n_glyph = len(_GLYPH_CODE_RE.findall(text))
        if n_glyph:
            ctrl_stripped += n_glyph * 4
            if n_glyph * 4 / max(len(text), 1) > _GLYPH_GARBAGE_RATIO:
                garbage.append(i)
            text = _GLYPH_CODE_RE.sub(" ", text)
        if _SURROGATE_RE.search(text):
            text, dropped = _fix_surrogates(text)
            ctrl_stripped += dropped
        texts.append(text)
    # 重复行剥离(水印串烙进真实文字层):在稀疏页判定前做——剥掉水印后
    # 部分页可能落进短页阈值,顺势进 OCR 复核(更准的识别路径)
    texts, _recurring_stripped = _strip_recurring_lines(texts)
    # OCR 候选:①无/近无文字层的页——空页直接候选(无可失去);非空短页
    # 先结构复核(_filter_scan_pages),纯短文本页(章末空白/整页图表的
    # 短图注)文字层可信,不再误送 OCR;②文字层垃圾页(控制字符/反爬
    # 字形码占比高);两者并集去重
    sparse = [i for i, t in enumerate(texts) if len(t) < _PAGE_TEXT_SPARSE]
    if sparse and ocr:
        sparse = _filter_scan_pages(data, texts, sparse)
    candidates = sorted(set(sparse) | set(garbage))
    if candidates and ocr:
        texts = _ocr_fill_pages(data, texts, candidates, stats=stats,
                                on_ocr_progress=on_ocr_progress,
                                ocr_engine=ocr_engine, page_ocr=page_ocr,
                                untrusted=set(garbage),
                                ocr_workers=ocr_workers)
    if stats is not None:
        stats["pages"] = len(texts)
        stats["ocrPages"] = len(candidates) if ocr else 0
        stats["ocrFilled"] = stats.get("ocrFilled", 0)
        if candidates and ocr:
            stats["ocrEngine"] = ocr_engine
        if ctrl_stripped:
            stats["ctrlStripped"] = ctrl_stripped
        if _recurring_stripped:
            stats["recurringStripped"] = _recurring_stripped
    _warn_watermark_scan(texts, ocr, stats)
    return "\n\n".join(t for t in texts if t)


# 一页文字层低于此字符数视为"疑似无文字层"(空页直接 OCR;非空短页
# 需结构证据——整页大图覆盖——才 OCR,见 _filter_scan_pages)。
# 10→50:水印戳扫描件的文字层被烙进每页固定短水印(如"XX研究院 内部收藏"
# =18 字),原阈值 10 恰好放行 → 只导入水印。50 让此类页进入 sparse,
# 再由 _filter_scan_pages 按整页大图覆盖做结构复核:真扫描页(整页图)
# 送 OCR 提取正文,无图覆盖的合法短页(章末空白/短图注)仍被挡住不误送。
_PAGE_TEXT_SPARSE = 50


def _filter_scan_pages(data: bytes, texts: List[str],
                       sparse: List[int]) -> List[int]:
    """短文字层页结构复核:保留"空文字层"与"整页大图覆盖"两种候选。

    判据用结构证据(图片对象在版面上的覆盖矩形,对象遍历不解码位图),
    不再用"字符少"一概而论——章末空白页/整页图表短图注是合法稀疏页,
    误送 OCR 会把图内刻度、装饰线识别成文本,反噬原本正确的好图注。
    pypdfium2 不可用时维持全候选(与 OCR 依赖缺失的降级路径一致)。
    """
    try:
        import pypdfium2
        from pypdfium2.raw import FPDF_PAGEOBJ_IMAGE
    except ImportError:
        return sparse
    kept: List[int] = []
    pdf = pypdfium2.PdfDocument(io.BytesIO(data))
    try:
        for i in sparse:
            if not texts[i]:
                kept.append(i)  # 空文字层:无可失去,必候选
                continue
            page = pdf[i]
            try:
                w, h = page.get_size()
                covered = 0.0
                for obj in page.get_objects():
                    if obj.type == FPDF_PAGEOBJ_IMAGE:
                        l, b, r, t = obj.get_bounds()
                        covered = max(covered, (r - l) * (t - b))
                if w * h > 0 and covered / (w * h) >= _SCAN_IMAGE_COVERAGE:
                    kept.append(i)
            finally:
                page.close()
    finally:
        pdf.close()
    return kept


def _warn_watermark_scan(texts: List[str], ocr: bool,
                         stats: Dict[str, int]) -> None:
    """文档级盲区告警:整册扫描件若每页都带水印文字层,页级结构检查
    判不出"有字但全是水印"——按页字符中位数兜底提醒,只告警不阻断。"""
    if not ocr or stats is None or len(texts) < 4:
        return
    lens = sorted(len(t) for t in texts if t)
    if not lens or stats.get("ocrFilled"):
        return
    if lens[len(lens) // 2] < _PAGE_TEXT_SPARSE * 2:
        logger.warning(
            f"pdf 共 {len(texts)} 页,文字层页字符中位数仅 "
            f"{lens[len(lens) // 2]} 且 OCR 无补充——疑似整册扫描件"
            "(文字层只有水印),导入内容可能不完整")

# ── OCR 资源治理(单例 + 线程/并发封顶) ─────────────────────
# RapidOCR 默认 intra_op_num_threads=-1:det/cls/rec 三个 ONNX session 每个
# 都吃满全部核;而 TaskManager 允许不同库的导入并行(TASK_WORKERS,默认 2),
# 叠加起来就是线程超额订阅的 CPU 风暴 + 双份模型内存。三道闸:
# ① 进程级单例——模型只加载一份;② 线程封顶(intra_op=2)——单次 Run
# 至多吃 2 核;③ 推理信号量——全局并发数×intra≤核数,TASK_WORKERS 并行
# 导入共享同一预算(旧版是整段推理锁:任意时刻仅 1 次 Run,单文档导入
# 只吃 1 核——多核生产机几十页扫描件要等很久,批量导入消化不动;
# 改为页内并行+全局信号量,单文档数倍加速,跨文档总预算不变)。
_OCR_INTRA_THREADS = 2
_OCR_RENDER_SCALE = 2.5  # ~180dpi,中文识别与速度的实测平衡点(上限)
_OCR_MAX_SIDE = 2000     # 对齐 RapidOCR Global.max_side_len 的内部降采样线
_OCR_LLM_CONCURRENCY = 3  # llm 引擎页级并发:网络调用无本地资源争抢
_OCR_ENGINE = None
_OCR_ENGINE_LOCK = threading.Lock()


def _ocr_infer_concurrency() -> int:
    """全局 OCR 推理并发(auto):cpu//intra,封顶 8 防大核机位图内存失控。

    硬件派生而非配置——预算语义是"整机共享",单文档想更温和用任务层
    ocr_workers 参数下调(只能降不能升,升预算必须换机器)。"""
    return max(1, min(8, (os.cpu_count() or 4) // _OCR_INTRA_THREADS))


def _build_ocr_engine():
    """构造一个 RapidOCR 实例(独立 session+各自的 intra 线程池)。"""
    from rapidocr_onnxruntime import RapidOCR

    return RapidOCR(intra_op_num_threads=_OCR_INTRA_THREADS)


# 并发推理用的实例池(队列借还):共享单例的并发 Run 会话内线程池上互相
# 排队——实测 4 路并发反而变慢;每 worker 独立 session 才真并行。
# 实例数=推理预算(~20MB/实例一次性投入),队列 get() 天然背压,兼任
# 并发上限(取代旧推理信号量)。
_OCR_ENGINE_QUEUE = None


def _ocr_engine_checkout():
    """借一个引擎实例(全部忙时阻塞——背压即并发上限)。"""
    global _OCR_ENGINE_QUEUE
    if _OCR_ENGINE_QUEUE is None:
        with _OCR_ENGINE_LOCK:
            if _OCR_ENGINE_QUEUE is None:
                import queue as _queue

                q = _queue.Queue()
                for _ in range(_ocr_infer_concurrency()):
                    q.put(_build_ocr_engine())
                _OCR_ENGINE_QUEUE = q
    return _OCR_ENGINE_QUEUE.get()


def _ocr_engine_checkin(eng) -> None:
    """归还引擎实例(识别完成/异常都须归还,防泄漏)。"""
    if _OCR_ENGINE_QUEUE is not None:
        _OCR_ENGINE_QUEUE.put(eng)


def _ocr_engine():
    """进程级 RapidOCR 单例(懒加载,双检锁)——单线程路径(测试/探测)用;
    并发路径走 _ocr_engine_checkout 独立实例池。"""
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        with _OCR_ENGINE_LOCK:
            if _OCR_ENGINE is None:
                _OCR_ENGINE = _build_ocr_engine()
    return _OCR_ENGINE


def _render_scale(page) -> float:
    """渲染倍率:2.5 封顶,且长边不超过 2000——超线的大图 RapidOCR 内部
    也会缩回 2000,先渲大图只是白占内存(A4@2.5 长边 2105px,缩掉 ~10%)。"""
    w, h = page.get_size()
    longest = max(w, h)
    return min(_OCR_RENDER_SCALE, _OCR_MAX_SIDE / longest) if longest > 0 else _OCR_RENDER_SCALE


def _ocr_fill_pages(data: bytes, texts: List[str], sparse_pages: List[int],
                    stats: Dict[str, int] = None, on_ocr_progress=None,
                    ocr_engine: str = "rapidocr", page_ocr=None,
                    untrusted=None, ocr_workers: int = 0) -> List[str]:
    """OCR 兜底:候选页(空文字层/整页大图的短文字层/文字层垃圾页)
    渲染成图 → 识别。

    ocr_engine: rapidocr(默认,本地 PP-OCR)/ llm(调用方注入的 page_ocr
    回调——任务层接多模态大模型;SDK 零领域知识,只认回调本身)。
    untrusted: 文字层已判定不可信的页码集(控制字符/反爬字形码密度超线)。
    默认 OCR 文本须比原文字层更长才替换——保护值得保护的好文本;但
    untrusted 页文字层本身就是假码(反爬字模页剥离假码后的残留空白/伪
    CJK 常仍长于 OCR 正文,"更长"闸反而把乱码保护下来),故只要有
    ≥_UNTRUSTED_MIN_CHARS 的识别产出就替换。
    OCR 依赖未安装时保持原行为(返回原文字层),由任务层按"无有效文本"
    报错——不因可选依赖缺失而炸掉 md/txt/文字层 pdf 的解析。
    """
    import pypdfium2

    def _should_replace(i: int, ocr_text: str) -> bool:
        if len(ocr_text) > len(texts[i]):
            return True
        return bool(untrusted and i in untrusted
                    and len(ocr_text) >= _UNTRUSTED_MIN_CHARS)

    def _degrade(reason: str) -> List[str]:
        logger.warning(reason)
        if stats is not None:
            stats["ocrFilled"] = 0
        return texts

    if ocr_engine == "llm":
        if page_ocr is None:
            return _degrade("pdf OCR 引擎=llm 但未注入识别回调(page_ocr),跳过 OCR")

        def _recognize(img) -> str:
            return (page_ocr(img) or "").strip()
    else:
        try:
            import rapidocr_onnxruntime  # noqa: F401  仅探测;实例走实例池
        except ImportError as e:
            return _degrade(f"pdf OCR 兜底不可用(未安装 rapidocr-onnxruntime): {e}")

        # 并发识别走实例池借还(共享单例会话内线程池排队,见
        # _OCR_ENGINE_QUEUE);_recognize(img, eng) 由调用方注入实例
        def _recognize(img, eng) -> str:
            result, _ = eng(img)
            return "\n".join(r[1] for r in (result or []))

    if on_ocr_progress:
        try:
            on_ocr_progress(0, len(sparse_pages))
        except Exception:  # noqa: BLE001  回调失败不影响识别
            pass
    pdf = pypdfium2.PdfDocument(io.BytesIO(data))
    filled = 0
    try:
        if ocr_engine == "llm":
            # llm 引擎:网络调用,无本地 CPU/内存争抢——页级并发(3 路)
            # 压缩 OCR 段耗时(14 页从 ~2 分钟压到 ~40 秒);渲染在主线程
            # 逐页做(pypdfium2 非线程安全),识别并发出去
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=_OCR_LLM_CONCURRENCY) as pool:
                futures = []
                for i in sparse_pages:
                    page = pdf[i]
                    try:
                        img = page.render(scale=_render_scale(page)).to_pil()
                    except Exception as e:  # noqa: BLE001
                        logger.warning(f"pdf 第 {i + 1} 页渲染失败(跳过): {e}")
                        page.close()
                        continue
                    page.close()
                    futures.append((i, pool.submit(_recognize, img)))
                for n, (i, fut) in enumerate(futures):
                    try:
                        ocr_text = fut.result(timeout=300)
                    except Exception as e:  # noqa: BLE001
                        logger.warning(f"pdf 第 {i + 1} 页 OCR 失败(跳过): {e}")
                        continue
                    if _should_replace(i, ocr_text):
                        texts[i] = ocr_text
                        filled += 1
                    if on_ocr_progress:
                        try:
                            on_ocr_progress(n + 1, len(sparse_pages))
                        except Exception:  # noqa: BLE001
                            pass
        else:
            # rapidocr 引擎(并行化):有界流水线——主线程串行渲染
            # (pypdfium2 非线程安全,与 llm 引擎同款),推理交线程池
            # (onnxruntime Run 释放 GIL,页间真并行)。三道闸:
            # ① 渲染闸(容量=worker 数)——worker 空闲才渲染下一页,在飞
            #   位图 ≤ worker 数(~10MB/页,几百页扫描件不会一次全渲爆
            #   内存,也不像 llm 引擎那样无界囤积);
            # ② 实例池队列——跨文档共享实例预算(实例数×intra≤核数),
            #   get() 阻塞即背压,单文档并行化不放大整机负载;
            # ③ VL 分层升级质量门(见 _VL_* 常注)——不过门的页按页
            #   升级多模态大模型转录。
            # worker 数=任务层注入(只降不升,封顶=实例池容量)或 auto
            # (cpu//2 封顶 8);回写按页序消费 future,与旧串行版行为一致。
            from concurrent.futures import ThreadPoolExecutor

            _budget = _ocr_infer_concurrency()
            _workers = max(1, min(int(ocr_workers or 0) or _budget, _budget))
            _render_gate = threading.Semaphore(_workers)

            def _vl_gate(i: int, ocr_text: str) -> bool:
                """质量门:rapidocr 该页产出是否需要升级 VL(见 _VL_* 常注)。"""
                _t = (ocr_text or "").strip()
                if len(_t) < _VL_ESCALATE_MIN_CHARS:
                    return True
                if untrusted and i in untrusted:
                    if not _should_replace(i, ocr_text):
                        return True
                    if len(_CJK_RE.findall(_t)) / max(len(_t), 1) < _VL_ESCALATE_MIN_CJK:
                        return True
                return False

            def _infer(i: int, img) -> str:
                eng = _ocr_engine_checkout()
                try:
                    text = _recognize(img, eng)
                finally:
                    _ocr_engine_checkin(eng)
                try:
                    # VL 分层升级:质量门不过的页在此按页升级(img 闭包仍存活,
                    # 主循环在全部 future 消费前不写 texts[i],读原文字层安全)。
                    # VL 产出更长才采纳(替换闸在主循环照常裁决);失败降级
                    # rapidocr 原产出,不阻断导入。
                    if page_ocr is not None and _vl_gate(i, text):
                        try:
                            vl_text = (page_ocr(img) or "").strip()
                            if len(vl_text) > len((text or "").strip()):
                                if stats is not None:
                                    stats["ocrVlEscalated"] = (
                                        stats.get("ocrVlEscalated", 0) + 1
                                    )
                                text = vl_text
                        except Exception as e:  # noqa: BLE001
                            logger.warning(
                                f"pdf 第 {i + 1} 页 VL 升级失败(降级 rapidocr 产出): {e}"
                            )
                    return text
                finally:
                    _render_gate.release()

            with ThreadPoolExecutor(max_workers=_workers) as pool:
                futures = []
                for i in sparse_pages:
                    _render_gate.acquire()
                    page = pdf[i]
                    try:
                        img = page.render(scale=_render_scale(page)).to_pil()
                    except Exception as e:  # noqa: BLE001
                        logger.warning(f"pdf 第 {i + 1} 页渲染失败(跳过): {e}")
                        page.close()
                        _render_gate.release()
                        continue
                    page.close()
                    futures.append((i, pool.submit(_infer, i, img)))
                for n, (i, fut) in enumerate(futures):
                    try:
                        ocr_text = fut.result(timeout=600)
                    except Exception as e:  # noqa: BLE001
                        logger.warning(f"pdf 第 {i + 1} 页 OCR 失败(跳过): {e}")
                        continue
                    if _should_replace(i, ocr_text):
                        texts[i] = ocr_text
                        filled += 1
                    if on_ocr_progress:
                        try:
                            on_ocr_progress(n + 1, len(sparse_pages))
                        except Exception:  # noqa: BLE001
                            pass
    finally:
        pdf.close()
    if stats is not None:
        stats["ocrFilled"] = filled
    logger.info(f"pdf OCR 兜底({ocr_engine}): "
                f"{len(sparse_pages)} 页无文字层,识别成功 {filled} 页")
    return texts


def _parse_docx(data: bytes) -> str:
    import docx
    document = docx.Document(io.BytesIO(data))
    parts: List[str] = []
    for para in document.paragraphs:
        text = (para.text or "").strip()
        if text:
            style = (para.style.name or "").lower()
            # 保留标题层级信息(切块的标题边界用)
            if "heading 1" in style:
                parts.append("# " + text)
            elif "heading 2" in style:
                parts.append("## " + text)
            elif "heading 3" in style:
                parts.append("### " + text)
            else:
                parts.append(text)
    for table in document.tables:
        for row in table.rows:
            cells = [(c.text or "").strip() for c in row.cells]
            line = " | ".join(c for c in cells if c)
            if line:
                parts.append(line)
    return "\n\n".join(parts)


# ── 切块:纯文本 → chunks ────────────────────────────────────

def _split_blocks(text: str) -> List[str]:
    """切成"结构块":标题行独立成块(保留 # 前缀),其余按空行分段。"""
    blocks: List[str] = []
    current: List[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if _is_heading_line(stripped):
            if current:
                blocks.append("\n".join(current).strip())
                current = []
            blocks.append(stripped)  # 标题独立成块(软边界)
        elif stripped == "":
            if current:
                blocks.append("\n".join(current).strip())
                current = []
        else:
            current.append(line)
    if current:
        blocks.append("\n".join(current).strip())
    return [b for b in blocks if b]


def _hard_split(block: str, max_chars: int) -> List[str]:
    """超长块按句读边界细切(句号/问叹号/分号/换行),仍超长则暴力截断。"""
    if len(block) <= max_chars:
        return [block]
    sentences = re.split(r"(?<=[。！？；;!?])\s*|\n", block)
    parts: List[str] = []
    buf = ""
    for sent in sentences:
        if not sent:
            continue
        while len(sent) > max_chars:  # 单句超长:暴力切
            if buf:
                parts.append(buf)
                buf = ""
            parts.append(sent[:max_chars])
            sent = sent[max_chars:]
        if len(buf) + len(sent) > max_chars and buf:
            parts.append(buf)
            buf = sent
        else:
            buf = buf + ("\n" if buf else "") + sent if buf else sent
    if buf:
        parts.append(buf)
    return parts


def sub_chunks_for_embedding(text: str, size: int = 500) -> List[str]:
    """向量化子切:按句读边界切成 ≤size 的段。

    抽取块可以是整章(structural_max 上限万级),而 embedding 输入有限
    (本地 bge-m3 实际按 4096 token 截断,超长部分对向量是隐形的;且单
    向量表达长文会语义稀释)。抽取按章、召回按段——子块 id 由调用方
    挂父块(f"{chunk_id}#i"),引用与去重按父块聚合。
    默认 500:Dify 对标口径——子段越小向量越聚焦、命中越准;连贯性由
    检索侧父子回带(命中子段回带父块上下文窗口)补足,不靠子段自身。
    """
    size = max(300, int(size or 500))
    return [p for p in _hard_split(text or "", size) if p.strip()]


def chunk_text(
    text: str,
    target_chars: int = 1200,
    overlap_chars: int = 100,
    max_chars: int = 3000,
    structural_max_chars: int = 10000,
) -> List[Dict[str, Any]]:
    """结构感知切块。Returns: [{seq, text, char_count}](seq 从 0 连续)。

    粒度策略(抽取与检索解耦的前提):
    - 结构块(标题开头:一章/一节)按 structural_max_chars 上限——能识别
      章节就不切,整章一块,超长章才在句读处兜底切;
    - 无结构纯文本维持 target_chars 软目标,max_chars 为其硬上限;
    - 向量化侧按需把结构块再子切(local_embeddings 实际仅 4096 token,
      长块尾部对向量是隐形的——抽取大块 + 向量小块,两头都最优)。
    """
    if not text or not text.strip():
        return []

    # 归一参数(防呆:非法配置不至于炸掉导入)
    target_chars = max(200, int(target_chars or 1200))
    max_chars = max(target_chars, int(max_chars or 3000))
    structural_max = max(max_chars, int(structural_max_chars or 10000))
    overlap_chars = max(0, min(int(overlap_chars or 0), target_chars // 2))

    chunks: List[str] = []
    buf = ""
    buf_structural = False   # 缓冲是否以标题开头(结构块:目录区/一章)
    buf_has_content = False  # 缓冲里是否混入过非标题正文(纯标题=目录行)
    for block in _split_blocks(text):
        is_head = _is_heading_line(block)
        # 标题 = 章节边界:上一缓冲含实质内容时结算,新章从标题重新起块。
        # 短于 _HEADING_FLUSH_MIN 的缓冲(孤立短行/单独"目录"两字)不值得
        # 独立成块,并入下一章。纯标题缓冲(目录页)不结算——目录行合并
        # 成尽量少的大块,而不是每行一个碎块(诛仙实测:逐行碎块让前 60+
        # 批 LLM 调用全为 0 实体)。
        if (is_head and buf and buf_has_content
                and len(buf) >= _HEADING_FLUSH_MIN):
            chunks.append(buf)
            buf = ""
            buf_structural = False
            buf_has_content = False
        if not is_head:
            # 正文到达而缓冲还是纯标题(目录区结束) → 目录自成一块结算,
            # 不与第一章正文粘连;短标题串(<40 字)并入正文。
            # 【坑位记录】标记必须在 pieces 循环前置位:放在循环后的话,
            # 章内第二个分段会把"标题+首段"误判成纯目录缓冲冲掉(实测踩过)
            if buf and not buf_has_content and len(buf) >= _HEADING_FLUSH_MIN:
                chunks.append(buf)
                buf = ""
                buf_structural = False
            buf_has_content = True
        for piece in _hard_split(block, max_chars):
            # 预切粒度 = max_chars:无结构路径的块硬上限不被突破;
            # 结构路径靠缓冲合并到 structural_max(碎件重组,不影响)
            # 结构块(标题开头)按 structural_max 上限:一章尽量一块——章内
            # 上下文完整,实体/关系不被章内切块打断;无结构纯文本维持
            # target_chars 软目标。超上限仍按句读细切兜底。
            ceiling = structural_max if (buf_structural or is_head) else target_chars
            if len(buf) + len(piece) + 1 > ceiling and buf:
                chunks.append(buf)
                buf = piece
                # 超限续段仍属同一章(结构上下文延续,标题在首块):
                # 保持结构标记,续段继续用 structural_max 上限,
                # 否则一章的后半会跌回 target 粒度被切碎
                buf_structural = buf_structural or is_head
            else:
                buf = buf + "\n" + piece if buf else piece
                buf_structural = buf_structural or is_head
    if buf:
        chunks.append(buf)

    # 相邻块重叠:后块带上前块尾部(跨块语义连续;标题块不加,避免污染)
    if overlap_chars > 0:
        overlapped: List[str] = []
        for i, c in enumerate(chunks):
            # 标题开头的块不加前块尾部。判定与切块软边界同源(_is_heading_line):
            # 曾只判 markdown #,中文章节标题块("第一章 xxx")被拼上上一章结尾,
            # 表现为"章标题在块中间"的假跨章
            if i == 0 or _is_heading_line(c.split("\n", 1)[0].strip()):
                overlapped.append(c)
                continue
            prev_tail = chunks[i - 1][-overlap_chars:]
            overlapped.append(prev_tail + "\n" + c)
        chunks = overlapped

    # 硬上限最终兜底(重叠可能超)
    final: List[str] = []
    for c in chunks:
        # 结构块允许到 structural_max,兜底切分用同一上限(无结构块
        # 本就 ≤ max_chars ≤ structural_max,不会被这里放大)
        final.extend(_hard_split(c, structural_max))

    return [
        {"seq": i, "text": t, "char_count": len(t)}
        for i, t in enumerate(final) if t.strip()
    ]
