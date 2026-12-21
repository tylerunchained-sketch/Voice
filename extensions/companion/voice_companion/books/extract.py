"""Isolated document parser. Read stdin only. Never load external relationships."""
from base64 import b64encode
from contextlib import closing
from html.parser import HTMLParser
from io import BytesIO
import json
import posixpath
import re
import sys
from urllib.parse import unquote
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile


SECTION = 3500
PAGE_LIMIT = 8000
UNPACKED_LIMIT = 64 << 20
OFFICE = (".docx", ".pptx", ".xlsx", ".odt", ".ods", ".odp")
PICTURES = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff", ".tif")


def decode(raw):
    for codec in ("utf-8-sig", "utf-16", "gb18030"):
        if codec == "utf-16" and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            continue
        try:
            text = raw.decode(codec)
            if "\0" not in text:
                return text
        except UnicodeError:
            pass
    raise ValueError("Unsupported encoding")


def clean(text):
    return "".join(c for c in text if c.isprintable() or c in "\t\n\r").strip()


def xml(raw):
    if b"<!DOCTYPE" in raw.upper() or b"\0" in raw:
        raise ValueError("Unsupported XML")
    return ElementTree.fromstring(raw)


def check_archive(archive):
    entries = archive.infolist()
    if (len(entries) > 4096 or sum(e.file_size for e in entries) > UNPACKED_LIMIT
            or len(archive.NameToInfo) != len(entries) or any(e.flag_bits & 1 for e in entries)):
        raise ValueError("Oversize, ambiguous or encrypted document")


class Body(HTMLParser):
    """Keep paragraph boundaries and the positions of headings and EPUB anchors."""
    _skip = {"head", "script", "style", "noscript", "template"}
    _blocks = {"p", "div", "br", "hr", "li", "section", "article", "blockquote", "tr", "pre"}
    _headings = {"h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self, raw):
        super().__init__()
        self.skip = self.level = self.size = 0
        self.lines, self.line, self.headings = [], [], []
        self.anchors = {}
        self.feed(decode(raw))
        self.close()
        self.flush()
        self.text = "\n".join(self.lines)

    def flush(self):
        if self.line:
            text = clean("".join(self.line))
            self.line.clear()
            if text:
                if self.level:
                    self.headings.append((self.size, self.level, text))
                self.lines.append(text)
                self.size += len(text) + 1

    def handle_starttag(self, tag, attrs):
        if tag in self._skip:
            self.skip += 1
        if not self.skip:
            if tag in self._blocks or tag in self._headings:
                self.flush()
            if tag in self._headings:
                self.level = int(tag[-1])
            for key, value in attrs:
                if key in {"id", "name"} and value:
                    self.anchors[value] = self.size

    def handle_endtag(self, tag):
        if tag in self._skip:
            self.skip = max(0, self.skip - 1)
        if not self.skip and (tag in self._blocks or tag in self._headings):
            self.flush()
            if tag in self._headings:
                self.level = 0

    def handle_data(self, data):
        if not self.skip:
            self.line.append(data)


def target(base, href):
    name, _, anchor = href.partition("#")
    path = posixpath.normpath(posixpath.join(posixpath.dirname(base), unquote(name))) if name else base
    return path, unquote(anchor)


def navigation(archive, name):
    # EPUB navigation documents may declare the HTML doctype. Only accept
    # that exact declaration, never DTDs or external XML entities.
    raw = re.sub(rb"<!DOCTYPE\s+html\s*>", b"", archive.read(name), flags=re.I)
    root = xml(raw)
    for nav in root.iterfind(".//{*}nav"):
        if not any(k.split("}")[-1] == "type" and "toc" in v.split() for k, v in nav.attrib.items()):
            continue
        for link in nav.iterfind(".//{*}a"):
            if link.get("href"):
                yield target(name, link.get("href")), clean("".join(link.itertext()))
    for point in root.iterfind(".//{*}navPoint"):
        content = point.find("{*}content")
        if content is not None and content.get("src"):
            yield target(name, content.get("src")), clean(point.findtext("{*}navLabel/{*}text", ""))


def epub(raw):
    with ZipFile(BytesIO(raw)) as archive:
        check_archive(archive)
        root = xml(archive.read("META-INF/container.xml"))
        opf = root.find(".//{*}rootfile").attrib["full-path"]
        package = xml(archive.read(opf))
        manifest, nav = {}, []
        for item in package.findall("./{*}manifest/{*}item"):
            path, _ = target(opf, item.attrib["href"])
            if item.get("media-type") in ("application/xhtml+xml", "text/html"):
                manifest[item.attrib["id"]] = path
            if "nav" in item.get("properties", "").split() or item.get("media-type") == "application/x-dtbncx+xml":
                nav.append(path)
        seen, anchors, chapters, texts = set(), {}, {}, []
        position = 0
        for item in package.findall("./{*}spine/{*}itemref"):
            path = manifest.get(item.get("idref"))
            if not path or path in seen:
                continue
            seen.add(path)
            body = Body(archive.read(path))
            if not body.text:
                continue
            anchors[path, ""] = position
            for fragment, offset in body.anchors.items():
                if offset < len(body.text):
                    anchors[path, fragment] = position + offset
            titles = body.headings or list(headings(body.text))
            for offset, level, title in titles or [(0, 1, posixpath.basename(path))]:
                chapters[position + offset] = level, title
            texts.append(body.text)
            position += len(body.text) + 1
        for path in dict.fromkeys(nav):
            try:
                for link, title in navigation(archive, path):
                    if title and link in anchors:
                        offset = anchors[link]
                        chapters[offset] = chapters.get(offset, (1,))[0], title
            except (ElementTree.ParseError, ValueError, KeyError):
                # Missing navigation metadata does not invalidate the spine.
                continue
        return "\n".join(texts), [(offset, *value) for offset, value in sorted(chapters.items())]


def office(raw, ext):
    with ZipFile(BytesIO(raw)) as archive:
        check_archive(archive)
        patterns = {".docx": r"word/document\.xml", ".pptx": r"ppt/slides/slide\d+\.xml",
                    ".xlsx": r"xl/worksheets/sheet\d+\.xml"}
        names = [name for name in archive.namelist()
                 if re.fullmatch(patterns.get(ext, r"content\.xml"), name, re.I)]
        names.sort(key=lambda s: re.sub(r"\d+", lambda m: m[0].zfill(10), s))
        strings = []
        if ext == ".xlsx" and "xl/sharedStrings.xml" in archive.NameToInfo:
            strings = ["".join(node.itertext()) for node in xml(archive.read("xl/sharedStrings.xml"))]
        remaining = UNPACKED_LIMIT
        for name in names:
            root = xml(archive.read(name))
            if ext == ".xlsx":
                for row in root.iterfind(".//{*}row"):
                    values = []
                    for cell in row.findall("{*}c"):
                        value = cell.findtext("{*}v", "")
                        if cell.get("t") == "s":
                            value = strings[int(value)]
                        elif cell.get("t") == "inlineStr":
                            value = "".join(cell.itertext())
                        remaining -= len(value) + 1
                        if remaining < 0:
                            raise ValueError("Oversize sheet")
                        values.append(value)
                    yield "\t".join(values)
            else:
                for node in root.iter():
                    if node.tag.rsplit("}", 1)[-1] in ("p", "h"):
                        paragraph = "".join(node.itertext())
                        remaining -= len(paragraph) + 1
                        if remaining < 0:
                            raise ValueError("Oversize text")
                        yield paragraph


_CHAPTER = re.compile(
    r"^(?:第\s*[〇零一二三四五六七八九十百千万两\d]+\s*[章卷回部节篇]|"
    r"(?:序章|楔子|引子|前言|终章|尾声|后记|番外|序言)(?:$|[\s:：])|"
    r"(?:chapter|part|book|section)\s+(?:\d+|[ivxlcdm]+|one|two|three|four|five|six|seven|eight|nine|ten|"
    r"eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty)\b|"
    r"(?:prologue|epilogue|preface|introduction)\b)", re.I)


def headings(text):
    fence = ""
    previous = None
    for line in re.finditer(r"[^\r\n]+", text):
        title = line[0].strip()
        if title.startswith(("\x60" * 3, "~~~")):
            if not fence or fence == title[:3]:
                fence = "" if fence else title[:3]
            previous = None
        elif fence or not title or len(title) > 256:
            previous = None
        elif match := re.match(r"^(#{1,6})\s+(.+?)(?:\s+#+)?$", title):
            yield line.start(), len(match[1]), match[2]
            previous = None
        elif _CHAPTER.match(title):
            yield line.start(), 1, title
            previous = None
        elif (previous and text[previous[2]:line.start()] in ("\n", "\r", "\r\n")
              and re.fullmatch(r"={3,}|-{3,}", title)):
            yield previous[0], 1 if title[0] == "=" else 2, previous[1]
            previous = None
        else:
            previous = line.start(), title, line.end()


def document(raw, ext):
    if ext == ".epub":
        return epub(raw)
    if ext in (".htm", ".html"):
        body = Body(raw)
        return body.text, body.headings
    if ext in OFFICE:
        return clean("\n".join(office(raw, ext))), []
    return clean(decode(raw)), []


def jpeg(raw):
    from PIL import Image, ImageOps
    with Image.open(BytesIO(raw), formats=["PNG", "JPEG", "WEBP", "GIF", "BMP", "TIFF"]) as image:
        if image.width * image.height > 32_000_000:
            raise ValueError("Oversize image")
        image.thumbnail((1600, 1600))
        pixels = ImageOps.exif_transpose(image).convert("RGB")
        pixels.info.clear()
        output = BytesIO()
        pixels.save(output, format="JPEG", quality=85)
        return "data:image/jpeg;base64," + b64encode(output.getvalue()).decode("ascii")


def page_text(doc, index):
    with closing(doc[index]) as page, closing(page.get_textpage()) as layer:
        return clean(layer.get_text_bounded())


def parts(raw, ext):
    if ext in PICTURES:
        yield "图片（首帧）", jpeg(raw)
    elif ext == ".pdf":
        import pypdfium2 as pdf
        with pdf.PdfDocument(raw) as doc:
            for i in range(len(doc)):
                text = page_text(doc, i)
                # Count scans and covers for compatibility with existing positions.
                for start in range(0, max(len(text), 1), SECTION):
                    yield text[start:start + SECTION], None
    else:
        text, _ = document(raw, ext)
        for start in range(0, len(text), SECTION):
            yield text[start:start + SECTION], None


def private_section(raw, ext, number):
    with closing(parts(raw, ext)) as stream:
        readable = ((i, text, image) for i, (text, image) in enumerate(stream, 1)
                    if i >= number and (text or image))
        index, text, image = next(readable, (number, "", None))
        return {"status": "found" if text or image else "no_text", "unit": "section", "number": index,
                "text": text, "image": image, "next": next(readable, (None,))[0]}


def locate(raw, ext, key):
    # Only conclusively invalid books can be excluded. Timeouts, resource
    # limits and unexpected parser failures must leave the search incomplete.
    if ext == ".epub":
        try:
            text, _ = epub(raw)
        except (BadZipFile, ElementTree.ParseError, KeyError):
            return {"unsupported": True}
    else:
        try:
            text = decode(raw)
        except ValueError:
            return {"unsupported": True}
    cleaned = re.sub(r"[\W_]+", "", text.casefold())
    start = cleaned.find(key)
    if start < 0:
        return None
    if cleaned.find(key, start + 1) >= 0:
        return ""
    remaining = start + len(key)
    for offset in range(0, len(text), SECTION):
        block = text[offset:offset+SECTION]
        width = len(re.sub(r"[\W_]+", "", block.casefold()))
        if remaining > width:
            remaining -= width
            continue
        for i, char in enumerate(block, offset):
            remaining -= sum(c.isalnum() for c in char.casefold())
            if remaining <= 0:
                return text[max(0, i-899):i+1]
    return ""


def match_span(text, query, start):
    """Return the earliest match in original characters, including ß → ss and i ↔ ı."""
    rest = text[start:]
    folded = query.casefold()
    hit = rest.casefold().find(folded)
    if rest.isascii() and query.isascii():
        return (start + hit, start + hit + len(query)) if hit >= 0 else None
    simple = re.search(re.escape(query), rest, re.I)
    if hit < 0:
        return (start + simple.start(), start + simple.end()) if simple else None
    # Locate the right block before mapping the folded span to original offsets.
    # Avoid a character-by-character Python scan of a whole large book.
    for left in range(0, len(rest), SECTION):
        width = len(rest[left:left + SECTION].casefold())
        if hit < width:
            break
        hit -= width
    begin = None
    end = hit + len(folded)
    for index in range(left, len(rest)):
        size = len(rest[index].casefold())
        hit -= size
        end -= size
        if begin is None and hit < 0:
            begin = index
        if end <= 0:
            if simple and simple.start() < begin:
                return start + simple.start(), start + simple.end()
            return start + begin, start + index + 1
    return None


def position(index):
    return index // SECTION + 1, index % SECTION


def excerpt(text, number, offset, unit, total, *, stop=None, **extra):
    end = min(offset + PAGE_LIMIT, stop if stop is not None else len(text))
    body = text[offset:end]
    return dict(status="found" if body else "no_text" if not text else "invalid_offset",
                unit=unit, number=number, offset=offset, total=total, text=body,
                next_offset=end if end < len(text) else None, next=number + 1 if number < total else None,
                **extra)


def pdf_headings(doc):
    found = False
    for bookmark in doc.get_toc():
        dest = bookmark.get_dest()
        index = dest.get_index() if dest else None
        title = clean(bookmark.get_title())
        if title and index is not None and 0 <= index < len(doc):
            found = True
            yield index + 1, 0, bookmark.level + 1, title
    if not found:
        for index in range(len(doc)):
            for offset, level, title in headings(page_text(doc, index)):
                yield index + 1, offset, level, title


def select_chapter(args, items, unit):
    """Resolve a title or index in one pass, retaining only the requested TOC page."""
    query = args.get("query", "").strip().casefold()
    number = args.get("number", 1)
    listing = args["action"] == "toc"
    matches, total, exact, stop = [], 0, False, None
    for index, (page, offset, level, title) in enumerate(items, 1):
        if not listing and matches and index == matches[0]["index"] + 1:
            if page == matches[0]["number"] and offset > matches[0]["offset"]:
                stop = offset
            if not query:
                break
        folded = title.casefold()
        if query not in folded:
            continue
        if not listing:
            if not query and index != number:
                continue
            if query == folded and not exact:
                matches, total, exact, stop = [], 0, True, None
            elif exact and query != folded:
                continue
        total += 1
        if (not listing or total >= number) and len(matches) < 40:
            matches.append(dict(index=index, title=title[:256], number=page, offset=offset, level=level))
    if listing:
        return dict(status="ok", unit=unit, chapters=matches, total=total,
                    next=number+40 if number+40 <= total else None)
    if not total:
        return {"status": "not_found"}
    if total > 1:
        return dict(status="ambiguous", unit=unit, chapters=matches, total=total)
    item = matches[0]
    return item["number"], item["offset"], stop, dict(chapter=item["title"], index=item["index"])


def pdf_read(raw, args):
    import pypdfium2 as pdf
    action, start = args["action"], args.get("number", 1)
    offset, query = args.get("offset", 0), args.get("query", "").strip()
    stop, extra = None, {}
    with pdf.PdfDocument(raw) as doc:
        if action in ("toc", "chapter"):
            resolved = select_chapter(args, pdf_headings(doc), "pdf_page")
            if isinstance(resolved, dict):
                return resolved
            start, offset, stop, extra = resolved
        for index in range(start - 1, len(doc)):
            label = doc.get_page_label(index) or ""
            if action == "label" and label.casefold() != query.casefold():
                continue
            text = page_text(doc, index)
            if action == "find":
                span = match_span(text, query, offset)
                if span is None:
                    offset = 0
                    continue
                left, right = span
                extra = dict(match=text[left:right], match_offset=left,
                             next_match={"number": index + 1, "offset": left + 1})
                if right > offset + PAGE_LIMIT:
                    offset = max(0, left - 1000)
            return excerpt(text, index + 1, offset, "pdf_page", len(doc), stop=stop, label=label, **extra)
    return {"status": "not_found"}


def library(raw, ext, args):
    if ext == ".pdf":
        return pdf_read(raw, args)
    action = args["action"]
    if action == "label":
        return {"status": "no_fixed_pages"}
    number = args.get("number", 1)
    offset = args.get("offset", 0)
    text, titles = document(raw, ext)
    stop, extra = None, {}
    if action in ("toc", "chapter"):
        items = ((*position(index), level, title) for index, level, title in titles or headings(text))
        resolved = select_chapter(args, items, "section")
        if isinstance(resolved, dict):
            return resolved
        number, offset, stop, extra = resolved
    if offset >= SECTION:
        return {"status": "invalid_offset"}
    if action == "find":
        span = match_span(text, args["query"].strip(), (number-1)*SECTION + offset)
        if span is None:
            return {"status": "not_found"}
        begin, end = span
        number, match_offset = position(begin)
        next_number, next_offset = position(begin + 1)
        # The search may straddle two sections. Keep the original section number
        # and expose the complete spelling, even when split at the boundary.
        extra = dict(match=text[begin:end], match_offset=match_offset,
                     next_match={"number": next_number, "offset": next_offset})
        offset = 0
    left = (number - 1) * SECTION
    if left >= len(text) and number != 1:
        return {"status": "not_found"}
    total = (len(text) + SECTION - 1) // SECTION
    return excerpt(text[left:left + SECTION], number, offset, "section", total, stop=stop, **extra)


def main():
    if len(sys.argv) == 3:
        sys.path.append(sys.argv[2])
    ext = sys.argv[1]
    args = json.loads(sys.stdin.buffer.readline())
    raw = sys.stdin.buffer.read()
    if args["action"] == "quote":
        return locate(raw, ext, args["key"])
    if args["action"] == "private":
        return private_section(raw, ext, args["number"])
    return library(raw, ext, args)


if __name__ == "__main__":
    print(json.dumps(main(), ensure_ascii=False))
