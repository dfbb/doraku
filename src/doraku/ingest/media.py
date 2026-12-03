from __future__ import annotations

import ipaddress
import os
import re
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup, Tag
from markdownify import markdownify as html_to_md

_MD_LINK_RE = re.compile(r"(!?\[[^\]]*\]\()([^)\s]+)((?:\s+\"[^\"]*\")?\))")
_MD_AUTOLINK_RE = re.compile(r"<(https?://[^>\s]+)>")
_MD_IMAGE_RE = re.compile(r"(!\[[^\]]*\]\()([^)\s]+)((?:\s+\"[^\"]*\")?\))")
_BARE_REDIRECT_RE = re.compile(
    r"https?://(?:link\.zhihu\.com/\?[^\s)>\]]+|(?:weibo\.cn|t\.sina\.com\.cn)/sinaurl\?[^\s)>\]]+)"
)
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_HEADING_RE = re.compile(r"^#{1,6}\s+")
_STANDALONE_IMG_RE = re.compile(r"^!\[[^\]]*\]\([^)]+\)\s*$")
_LANG_CLASS_RE = re.compile(r"(?:language|lang)-([A-Za-z0-9_+#.-]+)")

_MIME_TO_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/avif": ".avif",
}
_VALID_IMAGE_EXTS = frozenset(_MIME_TO_EXT.values())


def _is_safe_http_url(url: str) -> bool:
    if not url or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        return False
    parts = urlsplit(url)
    return parts.scheme.lower() in {"http", "https"} and bool(parts.hostname)


def _is_safe_remote_image_url(url: str) -> bool:
    if not _is_safe_http_url(url):
        return False
    host = (urlsplit(url).hostname or "").strip().lower()
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".internal")):
        return False
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return True
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def _normalize_url_scheme(raw: str) -> str:
    val = (raw or "").strip()
    if val.startswith("//"):
        return "https:" + val
    return val


def unwrap_redirect_url(url: str) -> str:
    """Unwrap Zhihu / Weibo redirect links and strip noisy Zhihu pin query flags."""
    raw = _normalize_url_scheme(url).replace("\\_", "_")
    if not raw:
        return ""
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower()
    if host == "link.zhihu.com":
        qs = dict(parse_qsl(parts.query, keep_blank_values=False))
        target = _normalize_url_scheme(unquote(qs.get("target") or ""))
        if _is_safe_http_url(target):
            return target
    if host in {"weibo.cn", "t.sina.com.cn"} and parts.path.rstrip("/") == "/sinaurl":
        qs = dict(parse_qsl(parts.query, keep_blank_values=False))
        target = _normalize_url_scheme(unquote(qs.get("u") or qs.get("toasturl") or ""))
        if _is_safe_http_url(target):
            return target
    if host in {"www.zhihu.com", "zhihu.com"} and parts.path.startswith("/pin/"):
        kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=False) if k != "native"]
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept, doseq=True), parts.fragment))
    return raw


def _pick_img_src(img: Tag) -> str:
    for attr in ("data-original", "data-actualsrc", "data-default-watermark-src", "data-src", "src"):
        val = _normalize_url_scheme(str(img.get(attr) or ""))
        if not val:
            continue
        if val.lower().startswith("data:image/svg"):
            continue
        if val.lower().startswith("data:") and len(val) < 128:
            continue
        return val
    return ""


def _code_lang_callback(el: Tag) -> str:
    candidates: list[str] = []
    for node in (el, el.find("code")):
        if not isinstance(node, Tag):
            continue
        cls = node.get("class")
        if isinstance(cls, list):
            candidates.extend(str(c) for c in cls)
        elif isinstance(cls, str):
            candidates.extend(cls.split())
        data_lang = node.get("data-lang")
        if data_lang:
            return str(data_lang).strip()
    for token in candidates:
        m = _LANG_CLASS_RE.match(token)
        if m:
            return m.group(1)
    return ""


def format_markdown(md: str) -> str:
    """Normalize ingested Markdown typography, unwrap redirect links, and tidy spacing."""
    if not md:
        return ""
    text = md.replace("\r\n", "\n").replace("\r", "\n")

    def _rewrite_link(match: re.Match[str]) -> str:
        prefix, url, suffix = match.group(1), match.group(2), match.group(3)
        cleaned = unwrap_redirect_url(url)
        return f"{prefix}{cleaned}{suffix}"

    lines = text.split("\n")
    out_lines: list[str] = []
    in_fence = False
    fence_marker = ""

    def _ensure_blank_before() -> None:
        if out_lines and out_lines[-1] != "":
            out_lines.append("")

    for raw_line in lines:
        stripped = raw_line.strip()
        fm = _FENCE_RE.match(stripped)
        if not in_fence and fm:
            _ensure_blank_before()
            out_lines.append(stripped)
            in_fence = True
            fence_marker = fm.group(1)[0] * len(fm.group(1))
            continue
        if in_fence:
            if stripped.startswith(fence_marker) and stripped.strip(fence_marker[0]) == "":
                out_lines.append(fence_marker)
                out_lines.append("")
                in_fence = False
                fence_marker = ""
            else:
                out_lines.append(raw_line.rstrip())
            continue

        line = raw_line.rstrip()
        if not line.strip():
            if out_lines and out_lines[-1] != "":
                out_lines.append("")
            continue

        line = _MD_LINK_RE.sub(_rewrite_link, line)
        line = _MD_AUTOLINK_RE.sub(
            lambda m: (lambda u: f"[{u}]({u})")(unwrap_redirect_url(m.group(1))),
            line,
        )
        line = _BARE_REDIRECT_RE.sub(lambda m: unwrap_redirect_url(m.group(0)), line)
        line_stripped = line.strip()

        if _HEADING_RE.match(line_stripped) or _STANDALONE_IMG_RE.match(line_stripped):
            _ensure_blank_before()
            out_lines.append(line_stripped)
            out_lines.append("")
            continue

        if line_stripped.startswith(">"):
            if out_lines and out_lines[-1] != "" and not out_lines[-1].lstrip().startswith(">"):
                out_lines.append("")
            out_lines.append(line_stripped)
            continue

        if out_lines and out_lines[-1].lstrip().startswith(">"):
            out_lines.append("")
        out_lines.append(line)

    result = "\n".join(out_lines)
    result = re.sub(r"\n{3,}", "\n\n", result).strip()
    return result


def clean_html_to_markdown(raw_html: str) -> str:
    """Convert platform HTML (Zhihu/Weibo/web) into clean, link-unwrapped, formatted Markdown."""
    if not raw_html:
        return ""
    soup = BeautifulSoup(raw_html, "html.parser")

    for tag in soup.find_all(["script", "style"]):
        tag.decompose()

    # Handle <figure> + <noscript> duplicate lazy-loading images cleanly
    for noscript in soup.find_all("noscript"):
        parent = noscript.parent
        sibling_has_img = False
        if isinstance(parent, Tag):
            for img in parent.find_all("img", recursive=False):
                if _pick_img_src(img):
                    sibling_has_img = True
                    break
        if sibling_has_img:
            noscript.decompose()
        else:
            noscript.unwrap()

    # Convert Zhihu inline/block math spans
    for math_el in soup.find_all("span", class_="ztext-math"):
        tex = str(math_el.get("data-tex") or math_el.get_text("", strip=True) or "").strip()
        if tex:
            is_block = tex.startswith(r"\[") or "\n" in tex
            math_el.replace_with(f"$$\n{tex}\n$$" if is_block else f"${tex}$")

    # Resolve lazy-loaded <img> and drop inline SVG placeholders
    for img in list(soup.find_all("img")):
        real_src = _pick_img_src(img)
        if not real_src:
            img.decompose()
            continue
        alt = str(img.get("alt") or "").strip()
        img.attrs = {"src": real_src}
        if alt:
            img["alt"] = alt

    # Flatten <figure> + <figcaption> into clean image alt + italic caption
    for fig in list(soup.find_all("figure")):
        img = fig.find("img")
        cap = fig.find("figcaption")
        cap_text = cap.get_text(" ", strip=True) if isinstance(cap, Tag) else ""
        if isinstance(img, Tag) and cap_text and not img.get("alt"):
            img["alt"] = cap_text
        if isinstance(cap, Tag):
            if cap_text and isinstance(img, Tag):
                cap.decompose()
            elif cap_text:
                p = soup.new_tag("p")
                em = soup.new_tag("em")
                em.string = cap_text
                p.append(em)
                cap.replace_with(p)
            else:
                cap.decompose()
        fig.unwrap()

    # Unwrap Zhihu/Weibo redirect links and simplify link-cards
    for anchor in list(soup.find_all("a")):
        href = unwrap_redirect_url(str(anchor.get("href") or ""))
        classes = anchor.get("class") or []
        if isinstance(classes, str):
            classes = classes.split()
        is_card = "link-card" in classes or anchor.has_attr("data-text")
        if is_card:
            card_title = str(anchor.get("data-text") or "").strip()
            if not card_title:
                t_el = anchor.find(class_=re.compile(r"title", re.I))
                card_title = t_el.get_text(" ", strip=True) if isinstance(t_el, Tag) else anchor.get_text(" ", strip=True)
            label = card_title or href
            anchor.clear()
            anchor.string = label
        if href:
            anchor["href"] = href
        if not anchor.get_text("", strip=True) and anchor.find("img") is None:
            anchor.decompose()

    md = html_to_md(
        str(soup),
        heading_style="ATX",
        bullets="-",
        code_language_callback=_code_lang_callback,
    )
    cleaned = format_markdown(md)
    if cleaned:
        return cleaned
    return format_markdown(soup.get_text("\n\n", strip=True))


def _derive_plain_title(md: str, *, max_len: int = 60) -> str:
    for line in md.splitlines():
        s = line.strip()
        if not s or s.startswith("![") or s.startswith("```"):
            continue
        s = re.sub(r"^#{1,6}\s+", "", s)
        s = re.sub(r"^>\s*", "", s)
        s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
        s = re.sub(r"[*_`]+", "", s)
        s = re.sub(r"\s+", " ", s).strip()
        if not s:
            continue
        if len(s) > max_len:
            return s[:max_len].rstrip() + "…"
        return s
    return ""


def render_zhihu_pin_content(raw_content: Any, content_html: str = "") -> tuple[str, str]:
    """Render a Zhihu pin's structured content list (or HTML) into (title, formatted_markdown)."""
    parts: list[str] = []
    if isinstance(raw_content, list):
        for seg in raw_content:
            if not isinstance(seg, dict):
                txt = str(seg or "").strip()
                if txt:
                    parts.append(clean_html_to_markdown(txt))
                continue
            seg_type = str(seg.get("type") or "").strip().lower()
            if seg_type == "image":
                img_url = _normalize_url_scheme(
                    str(seg.get("original_url") or seg.get("watermark_url") or seg.get("url") or "")
                )
                if img_url:
                    parts.append(f"![]({img_url})")
            elif seg_type in {"link", "link-card"}:
                link_url = unwrap_redirect_url(str(seg.get("url") or seg.get("href") or ""))
                link_title = str(seg.get("title") or seg.get("text") or link_url).strip()
                if link_url:
                    parts.append(f"[{link_title}]({link_url})")
            elif seg_type == "video":
                vid_url = unwrap_redirect_url(str(seg.get("url") or seg.get("playlist_url") or ""))
                vid_title = str(seg.get("title") or "视频链接").strip()
                if vid_url:
                    parts.append(f"[{vid_title}]({vid_url})")
            elif seg_type == "quote":
                q_text = clean_html_to_markdown(str(seg.get("content") or seg.get("text") or ""))
                if q_text:
                    parts.append("\n".join(f"> {ln}" for ln in q_text.splitlines()))
            else:
                seg_html = str(seg.get("content") or seg.get("own_text") or seg.get("text") or "").strip()
                if seg_html:
                    parts.append(clean_html_to_markdown(seg_html))
        body = format_markdown("\n\n".join(p for p in parts if p))
    else:
        body = clean_html_to_markdown(str(raw_content or content_html or ""))
    return _derive_plain_title(body), body


def _detect_image_ext(content_type: str, url: str, data: bytes) -> str | None:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ct in _MIME_TO_EXT:
        return _MIME_TO_EXT[ct]
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if ct.startswith("image/") and "svg" not in ct:
        suffix = Path(urlsplit(url).path).suffix.lower()
        if suffix in _VALID_IMAGE_EXTS:
            return suffix
        return ".img"
    return None


def _referer_for_image_host(url: str, fallback_referer: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    if host.endswith("zhimg.com"):
        return "https://www.zhihu.com/"
    if host.endswith(("sinaimg.cn", "weibocdn.com")):
        return "https://weibo.com/"
    if host.endswith("twimg.com"):
        return "https://x.com/"
    return fallback_referer


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp.", suffix=target.suffix, dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


async def localize_markdown_images(
    md: str,
    *,
    vault_dir: Path,
    doc_id: str,
    client: httpx.AsyncClient,
    referer: str = "",
    rel_prefix: str = "../../assets",
    max_images: int = 30,
    max_bytes: int = 10 * 1024 * 1024,
) -> tuple[str, list[str]]:
    """Download remote Markdown images into vault/raw/assets/<doc_id>/ and rewrite links."""
    if not md or "![" not in md:
        return md, []

    lines = md.split("\n")
    urls_to_fetch: list[str] = []
    seen: set[str] = set()
    in_fence = False
    fence_marker = ""

    for line in lines:
        stripped = line.strip()
        fm = _FENCE_RE.match(stripped)
        if not in_fence and fm:
            in_fence = True
            fence_marker = fm.group(1)[0] * len(fm.group(1))
            continue
        if in_fence:
            if stripped.startswith(fence_marker) and stripped.strip(fence_marker[0]) == "":
                in_fence = False
                fence_marker = ""
            continue
        for m in _MD_IMAGE_RE.finditer(line):
            raw_url = _normalize_url_scheme(m.group(2)).replace("\\_", "_")
            if raw_url not in seen and _is_safe_remote_image_url(raw_url):
                seen.add(raw_url)
                urls_to_fetch.append(raw_url)
                if len(urls_to_fetch) >= max_images:
                    break
        if len(urls_to_fetch) >= max_images:
            break

    if not urls_to_fetch:
        return md, []

    url_map: dict[str, str] = {}
    saved_attachments: list[str] = []
    asset_dir = vault_dir / "raw" / "assets" / doc_id
    seq = 0

    for img_url in urls_to_fetch:
        req_headers = {"Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"}
        ref = _referer_for_image_host(img_url, referer)
        if ref:
            req_headers["Referer"] = ref
        try:
            resp = await client.get(img_url, headers=req_headers)
            if resp.status_code != 200:
                continue
            data = resp.content
            if not data or len(data) > max_bytes:
                continue
            ext = _detect_image_ext(resp.headers.get("content-type", ""), img_url, data)
            if not ext:
                continue
            seq += 1
            filename = f"img_{seq:02d}{ext}"
            _atomic_write_bytes(asset_dir / filename, data)
            rel_vault = f"raw/assets/{doc_id}/{filename}"
            saved_attachments.append(rel_vault)
            url_map[img_url] = f"{rel_prefix.rstrip('/')}/{doc_id}/{filename}"
        except Exception:
            continue

    if not url_map:
        return md, []

    out_lines: list[str] = []
    in_fence = False
    fence_marker = ""
    for line in lines:
        stripped = line.strip()
        fm = _FENCE_RE.match(stripped)
        if not in_fence and fm:
            in_fence = True
            fence_marker = fm.group(1)[0] * len(fm.group(1))
            out_lines.append(line)
            continue
        if in_fence:
            if stripped.startswith(fence_marker) and stripped.strip(fence_marker[0]) == "":
                in_fence = False
                fence_marker = ""
            out_lines.append(line)
            continue

        def _replace_img(match: re.Match[str]) -> str:
            prefix, raw_url, suffix = match.group(1), match.group(2), match.group(3)
            norm = _normalize_url_scheme(raw_url).replace("\\_", "_")
            local_url = url_map.get(norm)
            return f"{prefix}{local_url}{suffix}" if local_url else match.group(0)

        out_lines.append(_MD_IMAGE_RE.sub(_replace_img, line))

    return "\n".join(out_lines), saved_attachments
