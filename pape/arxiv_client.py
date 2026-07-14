import os
import re
import shutil
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import List, Optional
from urllib.parse import urlencode

import requests

from .utils import warn


# New-style IDs: YYMM.NNNNN (4 or 5 digit suffix), optional vN
_NEW_ID = r"\d{4}\.\d{4,5}(?:v\d+)?"
# Old-style IDs: e.g. cs/0501001, math.GT/0309136
_OLD_ID = r"[a-zA-Z][a-zA-Z\-\.]+\/\d{7}(?:v\d+)?"

_RE_URL = re.compile(
    rf"^https?://(?:www\.)?arxiv\.org/(?:abs|pdf)/({_NEW_ID}|{_OLD_ID})(?:\.pdf)?/?$",
    re.IGNORECASE,
)
_RE_BARE = re.compile(rf"^({_NEW_ID}|{_OLD_ID})$")


VALID_EXAMPLES = (
    "https://arxiv.org/abs/1706.03762",
    "https://arxiv.org/pdf/1706.03762v5.pdf",
    "1706.03762",
    "cs/0501001",
)

_API_URL = "https://export.arxiv.org/api/query"
_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
}
_UA = {"User-Agent": "pape/0.1 (+https://arxiv.org)"}


@dataclass
class PaperMeta:
    arxiv_id: str           # versioned, e.g. "1706.03762v7"
    abs_url: str
    pdf_url: str
    title: str
    abstract: str
    published: str          # YYYY-MM-DD


def parse_identifier(raw: str) -> str:
    """Return the canonical arxiv id (possibly with vN). Raise ValueError otherwise."""
    if not raw:
        raise ValueError("empty input")
    raw = raw.strip()
    raw = re.sub(r"^arxiv:\s*", "", raw, flags=re.IGNORECASE).strip().rstrip("/")
    m = _RE_URL.match(raw) or _RE_BARE.match(raw)
    if not m:
        examples = "\n  ".join(VALID_EXAMPLES)
        raise ValueError("无法识别的 arxiv 链接或编号。合法示例：\n  " + examples)
    return m.group(1)


def strip_version(arxiv_id: str) -> str:
    return re.sub(r"v\d+$", "", arxiv_id)


# For pulling an id out of a browser-downloaded filename like "2604.14148v1.pdf".
_RE_ID_IN_TEXT_NEW = re.compile(rf"(?<![\w.])({_NEW_ID})")
_RE_ID_IN_TEXT_OLD = re.compile(rf"({_OLD_ID})")


def extract_id_from_text(text: str) -> Optional[str]:
    """Best-effort: find an arxiv id embedded in arbitrary text (e.g. a filename)."""
    if not text:
        return None
    m = _RE_ID_IN_TEXT_NEW.search(text) or _RE_ID_IN_TEXT_OLD.search(text)
    return m.group(1) if m else None


def local_meta(arxiv_id: str, title: str = "") -> PaperMeta:
    """Construct minimal metadata for a local PDF when online lookup isn't available."""
    short = arxiv_id
    return PaperMeta(
        arxiv_id=short,
        abs_url=f"https://arxiv.org/abs/{short}",
        pdf_url=f"https://arxiv.org/pdf/{short}",
        title=title or short,
        abstract="",
        published="",
    )


def import_local_pdf(src_path: str, dest_path: str) -> None:
    """Copy a local PDF into the library. Validates the header; raises RuntimeError."""
    src = os.path.expanduser(src_path)
    if not os.path.isfile(src):
        raise RuntimeError(f"本地文件不存在: {src}")
    try:
        with open(src, "rb") as f:
            head = f.read(5)
    except OSError as exc:
        raise RuntimeError(f"无法读取本地文件: {exc}") from exc
    if not head.startswith(b"%PDF"):
        raise RuntimeError("该文件不是有效的 PDF（首字节异常）")
    tmp = dest_path + ".part"
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dest_path)
    except OSError as exc:
        _safe_remove(tmp)
        raise RuntimeError(f"复制本地 PDF 失败: {exc}") from exc


def _entry_to_meta(entry: ET.Element) -> PaperMeta:
    id_url = (entry.findtext("atom:id", default="", namespaces=_NS) or "").strip()
    # id_url looks like "http://arxiv.org/abs/1706.03762v7"
    short_id = id_url.rsplit("/abs/", 1)[-1].strip()
    title = " ".join((entry.findtext("atom:title", default="", namespaces=_NS) or "").split())
    summary = (entry.findtext("atom:summary", default="", namespaces=_NS) or "").strip()
    published = (entry.findtext("atom:published", default="", namespaces=_NS) or "")[:10]
    pdf_url = ""
    for link in entry.findall("atom:link", _NS):
        if link.get("type") == "application/pdf" or link.get("title") == "pdf":
            pdf_url = link.get("href", "")
            break
    if not pdf_url and short_id:
        pdf_url = f"https://arxiv.org/pdf/{short_id}"
    return PaperMeta(
        arxiv_id=short_id,
        abs_url=f"https://arxiv.org/abs/{short_id}" if short_id else id_url,
        pdf_url=pdf_url,
        title=title,
        abstract=summary,
        published=published,
    )


def _arxiv_get(params: dict, timeout: int = 20, retries: int = 2) -> ET.Element:
    """GET arxiv API with a hard per-request timeout. Returns parsed feed root."""
    url = f"{_API_URL}?{urlencode(params)}"
    last_exc: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(url, headers=_UA, timeout=timeout)
            if resp.status_code == 429:
                raise RuntimeError(
                    "arxiv 接口暂时限流 (HTTP 429)。请稍候 1-2 分钟再重试。"
                )
            resp.raise_for_status()
            root = ET.fromstring(resp.content)
            return root
        except RuntimeError:
            raise  # don't retry on 429 — won't help
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(1)
                continue
    raise RuntimeError(f"查询 arxiv 失败: {last_exc}")


def fetch_metadata(arxiv_id: str) -> PaperMeta:
    """Query arxiv.org for metadata by id. Raises RuntimeError on failure."""
    root = _arxiv_get({"id_list": arxiv_id, "max_results": 1})
    entries = root.findall("atom:entry", _NS)
    if not entries:
        raise RuntimeError(f"未在 arxiv 找到 id={arxiv_id}，请确认编号正确")
    return _entry_to_meta(entries[0])


def search_arxiv(query: str, n: int = 5) -> List[PaperMeta]:
    """Full-text search arxiv.org. Returns up to n results sorted by relevance."""
    if not query.strip():
        return []
    root = _arxiv_get({
        "search_query": f"all:{query}",
        "max_results": n,
        "sortBy": "relevance",
        "sortOrder": "descending",
    })
    return [_entry_to_meta(e) for e in root.findall("atom:entry", _NS)]


def download_pdf(pdf_url: str, dest_path: str, connect_timeout: int = 15,
                 read_timeout: int = 60, retries: int = 5) -> None:
    """Stream-download a PDF, resuming across attempts.

    On flaky links (proxies, packet loss) a connection often drops mid-transfer.
    We keep the ``.part`` file between retries and resume with an HTTP Range
    request so each attempt continues where the last left off instead of
    restarting from zero. ``read_timeout`` is per-chunk (time between bytes),
    not a cap on total download time.
    """
    tmp_path = dest_path + ".part"
    last_exc: Optional[Exception] = None
    expected_total: Optional[int] = None
    printed_size = False

    def _part_size() -> int:
        try:
            return os.path.getsize(tmp_path)
        except OSError:
            return 0

    for attempt in range(1, retries + 1):
        have = _part_size()
        headers = dict(_UA)
        if have > 0:
            headers["Range"] = f"bytes={have}-"
        try:
            with requests.get(pdf_url, stream=True,
                              timeout=(connect_timeout, read_timeout),
                              headers=headers) as resp:
                if resp.status_code == 416:
                    # Requested range past the end — either already complete or a
                    # stale .part. If it matches the expected size, accept it;
                    # otherwise discard and restart from scratch next attempt.
                    if expected_total is not None and have == expected_total:
                        pass  # fall through to validation below
                    else:
                        _safe_remove(tmp_path)
                        raise RuntimeError("续传范围失效，已重置，将重新下载")
                elif resp.status_code == 206:
                    mode = "ab"  # server honoured Range — append
                elif resp.status_code == 200:
                    mode = "wb"  # server ignored Range — start over
                    have = 0
                else:
                    resp.raise_for_status()
                    mode = "wb"
                    have = 0

                if resp.status_code in (200, 206):
                    # Derive the full size for progress + completeness check.
                    if expected_total is None:
                        cr = resp.headers.get("Content-Range")
                        if cr and "/" in cr:
                            try:
                                expected_total = int(cr.rsplit("/", 1)[-1])
                            except ValueError:
                                pass
                        elif resp.status_code == 200:
                            cl = resp.headers.get("Content-Length")
                            if cl:
                                try:
                                    expected_total = int(cl)
                                except ValueError:
                                    pass
                    if expected_total and not printed_size:
                        print(f"  下载中… {expected_total / 1024 / 1024:.1f} MB")
                        printed_size = True
                    with open(tmp_path, mode) as f:
                        for chunk in resp.iter_content(chunk_size=64 * 1024):
                            if chunk:
                                f.write(chunk)

            # Completeness check: if we know the size, require a full file.
            if expected_total is not None and _part_size() < expected_total:
                raise RuntimeError(
                    f"下载不完整 ({_part_size()}/{expected_total} bytes)"
                )
            with open(tmp_path, "rb") as f:
                head = f.read(5)
            if not head.startswith(b"%PDF"):
                _safe_remove(tmp_path)  # corrupt — don't resume onto garbage
                raise RuntimeError("下载到的文件不是 PDF（首字节异常）")
            os.replace(tmp_path, dest_path)
            return
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                got = _part_size()
                where = f"，已缓存 {got / 1024 / 1024:.1f} MB" if got else ""
                warn(f"  第 {attempt}/{retries} 次下载中断，重试中{where}…")
                time.sleep(min(2 ** attempt, 10))
                continue
            break
    _safe_remove(tmp_path)
    raise RuntimeError(f"下载 PDF 失败（已重试 {retries} 次）: {last_exc}")


def _safe_remove(path: str) -> None:
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass
