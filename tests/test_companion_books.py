"""Fictional books only. Use real parser subprocesses and an isolated state directory."""
import base64
from hashlib import sha256
from importlib.util import find_spec
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "extensions/companion"))

from voice_companion.books import Books, files, quotes
from voice_companion.books.extract import library, match_span


WHO = dict(audience="reader", session="conversation")
LINE = "纸船沿着月光漂向远方"


def make_pdf(pages=45, *, long_page=False):
    """A scan-only cover, printed labels, text layers and two bookmark destinations."""
    ids = " ".join(f"{4+i*2} 0 R" for i in range(pages))
    outline = 4 + 2 * pages
    objects = [
        f"<< /Type /Catalog /Pages 2 0 R /Outlines {outline} 0 R "
        "/PageLabels << /Nums [0 << /S /r >> 1 << /S /D >>] >> >>",
        f"<< /Type /Pages /Count {pages} /Kids [{ids}] >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    for i in range(pages):
        stream = f"BT /F1 16 Tf 20 500 Td (Sail {i+1}) Tj ET" if i else ""
        if i == 2 and long_page:
            rows = [f"Line {n:03d} " + "ABCDEF"*15 for n in range(200)]
            rows[110] = "Beyond the first window"
            stream = "BT /F1 2 Tf 20 760 Td 3 TL " + " T* ".join(f"({row}) Tj" for row in rows) + " ET"
        objects += [f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {5+2*i} 0 R "
                    "/Resources << /Font << /F1 3 0 R >> >> >>",
                    f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream"]
    objects += [f"<< /Type /Outlines /First {outline+1} 0 R /Last {outline+2} 0 R /Count 2 >>",
                f"<< /Title (Harbor) /Parent {outline} 0 R /Next {outline+2} 0 R /Dest [6 0 R /Fit] >>",
                f"<< /Title (River) /Parent {outline} 0 R /Prev {outline+1} 0 R /Dest [8 0 R /Fit] >>"]
    data = "%PDF-1.7\n"
    xref = ["0000000000 65535 f \n"]
    for i, body in enumerate(objects, 1):
        xref.append(f"{len(data):010} 00000 n \n")
        data += f"{i} 0 obj\n{body}\nendobj\n"
    return (data + f"xref\n0 {len(xref)}\n" + "".join(xref) +
            f"trailer\n<< /Size {len(xref)} /Root 1 0 R >>\nstartxref\n{len(data)}\n%%EOF\n").encode()


def make_epub(path, body):
    with ZipFile(path, "w") as book:
        book.writestr("META-INF/container.xml", '<container><rootfile full-path="v/book.opf"/></container>')
        book.writestr("v/book.opf", '<package><manifest>'
                      '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
                      '<item id="b" href="second%20file.xhtml" media-type="application/xhtml+xml"/>'
                      '<item id="a" href="first.xhtml" media-type="application/xhtml+xml"/>'
                      '</manifest><spine><itemref idref="b"/><itemref idref="a"/></spine></package>')
        book.writestr("v/nav.xhtml", '<html xmlns:epub="http://www.idpf.org/2007/ops"><body>'
                      '<nav epub:type="toc"><ol><li><a href="second%20file.xhtml#here">起航</a></li>'
                      '<li><a href="first.xhtml">靠岸</a></li></ol></nav></body></html>')
        book.writestr("v/first.xhtml", "<p>后文不可提前。</p>")
        book.writestr("v/second file.xhtml", '<script>skip</script><h1 id="here">卷一</h1>' + body)


class Example(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.data = self.root / "state"
        self.books = Books(self.data)
        self.addCleanup(self.books.close)
        self.folder = self.books.library

    def write(self, title, text):
        path = self.folder / title
        path.write_text(text, encoding="utf-8", newline="\n")
        return path

    def tool(self, action, *, mode="reading", who=WHO, **args):
        return self.books.tool({"action": action, **args}, mode=mode, **who)

    def book(self, title="", mode="reading"):
        return self.tool("list", mode=mode, query=title)["books"][0]["book"]


class Reading(Example):
    def test_empty_start_reopen_select_resume_and_discuss(self):
        self.assertEqual(self.tool("list")["books"], [])
        self.assertEqual(self.tool("read")["status"], "list_again")
        original = "风" * 3500 + "水" * 3500 + "落日。"
        path = self.write("纸船.txt", original)
        metadata = path.stat()
        number = self.book("纸船")
        self.assertEqual(self.tool("select", book=number)["status"], "selected")
        self.assertEqual(self.tool("read")["text"], original[:3500])
        self.books.close()
        self.books = Books(self.data)
        self.addCleanup(self.books.close)
        self.assertEqual(self.tool("progress")["next"], 2)
        self.assertEqual(self.tool("continue")["text"], original[3500:7000])
        other = dict(WHO, session="new conversation")
        self.assertEqual(self.tool("continue", who=other)["status"], "list_again")
        self.assertEqual(self.tool("continue", who=other, book=number)["text"], "落日。")
        self.assertTrue(self.tool("progress")["finished"])
        self.assertEqual(self.tool("continue")["status"], "finished")
        self.assertEqual(self.tool("find", query="落日")["number"], 3)
        self.assertEqual(path.read_text(encoding="utf8"), original)
        self.assertEqual(path.stat().st_mtime_ns, metadata.st_mtime_ns)
        stored = (self.data / "books.sqlite3").read_bytes()
        for private in ("纸船", "落日", str(self.folder)):
            self.assertNotIn(private.encode(), stored)

    def test_conversation_selection_and_audience_cursors_are_isolated(self):
        self.write("One.txt", "A" * 3500 + "another")
        self.write("Two.txt", "B" * 3500 + "more")
        one, two = self.book("one"), self.book("TWO")
        second_chat = dict(WHO, session="second")
        another_user = dict(WHO, audience="different")
        self.tool("read", book=one)
        self.tool("read", book=two, who=second_chat)
        self.assertEqual(self.tool("progress")["title"], "One.txt")
        self.assertEqual(self.tool("progress", who=second_chat)["title"], "Two.txt")
        self.assertEqual(self.tool("progress", who=another_user)["status"], "list_again")
        self.assertEqual(self.tool("continue", who=another_user, book=one)["number"], 1)
        self.assertEqual(self.tool("continue", book=one, mode="solitude")["number"], 1)
        self.assertEqual(self.tool("continue")["text"], "another")

    def test_markdown_chapters_and_in_section_cursor(self):
        text = ("# 第一章 纸船\n序。\n~~~\n# 代码\n~~~\n## 回忆\n月亮。\n"
                "# 第二章 风筝\n河水。\n## 回忆\n浪花。")
        self.write("流星.md", text)
        toc = self.tool("toc", book=self.book())
        self.assertEqual([item["title"] for item in toc["chapters"]],
                         ["第一章 纸船", "回忆", "第二章 风筝", "回忆"])
        self.assertEqual(self.tool("chapter", query="回忆")["status"], "ambiguous")
        selected = self.tool("chapter", query="风筝")
        self.assertEqual(selected["index"], 3)
        self.assertEqual(selected["text"], "# 第二章 风筝\n河水。\n")
        self.assertEqual(self.tool("continue")["text"], "## 回忆\n浪花。")
        self.assertIn("月亮", self.tool("chapter", number=2)["text"])
        self.assertEqual(self.tool("label", query="1")["status"], "no_fixed_pages")
        self.assertEqual(self.tool("chapter", number=99)["status"], "not_found")

    def test_exact_title_precedes_partial_matches_and_preserves_punctuation(self):
        self.write("guide.md", "# C# 工具\n介绍\n# C#\n示例。\n# C# 附录\n参考。")
        chapter = self.tool("chapter", book=self.book(), query="C#")
        self.assertEqual((chapter["index"], chapter["text"]), (2, "# C#\n示例。\n"))
        self.assertEqual(self.tool("toc", query="附录")["chapters"][0]["index"], 3)

    def test_large_catalog_and_plain_chapters_paginate(self):
        names = []
        for i in range(58):
            name = f"{i:02} " + "舟"*94 + ".txt"
            names.append(name)
            self.write(name, "\n".join(f"第{n}章\n正文{n}" for n in range(1, 44)))
        received = []
        number = 1
        while number:
            page = self.tool("list", number=number)
            self.assertLessEqual(len(json.dumps(page["books"], ensure_ascii=False)), 8000)
            received.extend(item["title"] for item in page["books"])
            number = page["next"]
        self.assertEqual(received, names)
        toc = self.tool("toc", book=self.book())
        self.assertEqual(toc["next"], 41)
        self.assertEqual(self.tool("toc", number=41)["chapters"][0]["title"], "第41章")
        self.assertEqual(self.tool("chapter", query="第43章")["text"], "第43章\n正文43")

    def test_unicode_original_sections_and_repeated_search(self):
        text = "ß" * 1800 + "Straße" + "树"*1694 + "Straße"
        for number, query in [(1, "Straße"), (1, "STRASSE"), (2, "strasse")]:
            result = library(text.encode(), ".txt", dict(action="find", query=query, number=number))
            self.assertEqual(result["number"], number)
            self.assertEqual(result["match"], "Straße")
        self.assertEqual(match_span("ısland" + "树"*3494 + "island", "island", 0), (0, 6))
        self.assertEqual(match_span("Sail 43", "Saİl 43", 0), (0, 7))
        self.write("船.md", "甲"*3499 + "日落之后又日落")
        one = self.tool("find", book=self.book(), query="日落")
        self.assertEqual((one["number"], one["match"], one["match_offset"]), (1, "日落", 3499))
        two = self.tool("find", query="日落", **one["next_match"])
        self.assertEqual(two["number"], 2)
        self.assertEqual(self.tool("find", query="日落", **two["next_match"])["status"], "not_found")

    def test_epub_spine_nav_and_inline_text(self):
        make_epub(self.folder/"旅程.epub", "<p>纸船<strong>沿着</strong>月光漂向远方。</p>")
        result = self.tool("read", book=self.book())
        self.assertEqual(result["text"], "卷一\n" + LINE + "。\n后文不可提前。")
        toc = self.tool("toc")
        self.assertEqual([item["title"] for item in toc["chapters"]], ["起航", "靠岸"])
        self.assertEqual(self.tool("chapter", query="靠岸")["text"], "后文不可提前。")
        self.assertNotIn("后文", self.tool("chapter", query="起航")["text"])

    @skipUnless(find_spec("pypdfium2"), "PDFium is supplied with the optional extension")
    def test_pdf_file_page_label_bookmark_and_scan_cover(self):
        (self.folder / "Boat.pdf").write_bytes(make_pdf())
        book = self.book()
        cover = self.tool("read", book=book)
        self.assertEqual((cover["status"], cover["text"], cover["number"]), ("no_text", "", 1))
        self.assertEqual(self.tool("continue")["text"], "Sail 2")
        self.assertEqual(self.tool("read", number=43)["text"], "Sail 43")
        self.assertEqual(self.tool("label", query="43")["text"], "Sail 44")
        self.assertEqual(self.tool("label", query="i")["number"], 1)
        self.assertEqual(self.tool("read", number=46)["status"], "not_found")
        for spelling in ("sail 43", "saıl 43", "Saİl 43"):
            self.assertEqual(self.tool("find", query=spelling)["number"], 43)
        self.assertEqual(self.tool("toc")["chapters"][1]["number"], 3)
        self.assertEqual(self.tool("chapter", query="River")["text"], "Sail 3")
        private = self.tool("continue", mode="solitude", book=book)
        self.assertEqual((private["number"], private["text"], private["next"]), (2, "Sail 2", 3))
        self.assertEqual(private["source"].split(":")[-1], "1")

    @skipUnless(find_spec("pypdfium2"), "PDFium is supplied with the optional extension")
    def test_long_pdf_page_search_and_continuation_keep_real_page(self):
        (self.folder / "Long.pdf").write_bytes(make_pdf(4, long_page=True))
        first = self.tool("read", book=self.book(), number=3)
        self.assertEqual(first["next_offset"], 8000)
        second = self.tool("continue")
        self.assertEqual((second["number"], second["offset"]), (3, 8000))
        third = self.tool("continue")
        self.assertEqual((third["number"], third["offset"]), (3, 16000))
        self.assertEqual(self.tool("continue")["text"], "Sail 4")
        page = first["text"] + second["text"] + third["text"]
        self.assertEqual(page.count("Line "), 199)
        self.assertIn("Line 199", page)
        found = self.tool("find", query="beyond the first window")
        self.assertGreater(found["match_offset"], 8000)
        self.assertEqual(found["match_offset"], page.index("Beyond"))
        self.assertIn("Beyond the first window", found["text"])

    def test_office_formats_unknown_plain_text_and_html(self):
        examples = {"notes.docx": ("word/document.xml", "<doc><p><t>纸船</t></p></doc>"),
                    "show.pptx": ("ppt/slides/slide1.xml", "<slide><p><t>纸船</t></p></slide>"),
                    "sheet.xlsx": ("xl/worksheets/sheet1.xml", '<x><row><c t="s"><v>0</v></c></row></x>'),
                    "notes.odt": ("content.xml", "<text><h>纸船</h></text>")}
        for title, (member, content) in examples.items():
            with ZipFile(self.folder/title, "w") as archive:
                archive.writestr(member, content)
                if title.endswith(".xlsx"):
                    archive.writestr("xl/sharedStrings.xml", "<values><t>纸船</t></values>")
        self.write("page.html", "<head>跳过</head><script>skip()</script><p>纸船</p>")
        (self.folder/"local.prose").write_bytes("纸船".encode("gb18030"))
        (self.folder/"local.unicode").write_bytes("纸船".encode("utf16"))
        for item in self.tool("list")["books"]:
            with self.subTest(title=item["title"]):
                self.assertEqual(self.tool("read", book=item["book"])["text"], "纸船")
        self.assertEqual(self.tool("list")["total"], 7)


class Boundaries(Example):
    def test_only_listed_local_items_and_explicit_arguments(self):
        self.write("one.txt", "标题。")
        (self.folder / "nested").mkdir()
        for name in ("nested/no.txt", ".skip.md", "~temp.txt", "fake.exe", "audio.mp3"):
            self.write(name, LINE)
        link = self.write("link.txt", LINE)
        (self.folder / "copy.md").hardlink_to(link)
        (self.folder / "bin.unknown").write_bytes(b"\x00\xfe\x01")
        (self.folder / "zip.prose").write_bytes(b"PK\x03\x04")
        with (self.folder / "huge.txt").open("wb") as stream:
            stream.truncate(files.LIMIT+1)
        result = self.tool("list")
        self.assertEqual([item["title"] for item in result["books"]], ["one.txt"])
        self.assertNotIn(str(self.folder), json.dumps(result))
        self.assertFalse(self.books.quote(f"“{LINE}”", **WHO))
        with patch.object(files, "parse", side_effect=AssertionError):
            for args in (None, [], {}, dict(action="read", book="one.txt"), dict(action="read", path="x"),
                         dict(action="read", number=True), dict(action="read", offset=-1),
                         dict(action="read", mode="reading"),
                         dict(action="read", book="../one.txt"), dict(action="find", query="x"*401),
                         dict(action="private"), dict(action="quote"), dict(action="list", number=2**31)):
                self.assertEqual(self.books.tool(args, **WHO), {"status": "unavailable"})
            self.assertEqual(self.tool("list", mode="technical")["status"], "unavailable")
            self.assertEqual(self.tool("find", book=self.book())["status"], "missing_query")
            self.assertEqual(self.tool("list", who=dict(WHO, audience=""))["status"], "unavailable")
            self.assertFalse(self.books.is_listed("../one.txt", self.book()))

    def test_invalid_library_cannot_create_or_read_another_folder(self):
        for path in (self.root/"absent", Path("relative"), self.data, self.folder/"..", self.root.anchor):
            with self.subTest(path=path):
                books = Books(self.data, Path(path))
                self.assertEqual(books.tool(dict(action="list"), **WHO), {"status": "unavailable"})
                books.close()
        self.assertFalse((self.root/"absent").exists())
        library = self.root / "My books"
        library.mkdir()
        (library / "book.md").write_text("inside", encoding="utf8")
        custom = Books(self.data, library)
        self.addCleanup(custom.close)
        self.assertEqual(custom.tool(dict(action="list"), **WHO)["books"][0]["title"], "book.md")
        self.assertEqual([path.name for path in library.iterdir()], ["book.md"])

    @skipUnless(os.name == "nt", "Windows volume and attribute checks")
    def test_windows_hidden_files_and_remote_drive(self):
        visible = self.write("visible.txt", "visible")
        hidden = self.write("hidden.txt", LINE)
        self.assertTrue(files._windows.SetFileAttributesW(str(hidden), 2))
        self.assertEqual(self.tool("list")["total"], 1)
        self.assertTrue(visible.exists())
        with patch.object(files._windows, "GetDriveTypeW", return_value=4), \
                patch("os.listdir", side_effect=AssertionError):
            self.assertEqual(self.tool("list")["status"], "unavailable")
        with patch("os.listdir", side_effect=AssertionError):
            with self.assertRaises(ValueError):
                list(files.inventory(Path(r"\\offline.invalid\example\books")))

    def test_stale_identifier_and_mid_read_change(self):
        path = self.write("boat.md", "before")
        book = self.book()
        self.tool("read", book=book)
        before = path.stat()
        path.write_text("edited", encoding="utf8")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertNotEqual(book, self.book())
        self.assertEqual(self.tool("continue")["status"], "list_again")
        self.assertEqual(self.tool("read", book=book)["status"], "list_again")
        self.assertEqual(self.tool("list")["books"][0]["number"], 1)
        entry = files.identify(self.folder, path.name)
        path.unlink()
        with patch.object(files, "inventory", return_value=[entry]), patch.object(files, "parse") as parse:
            self.assertEqual(self.tool("read", book=entry.book)["status"], "changed")
            parse.assert_not_called()
        path = self.write("boat.md", "published")

        def change(*unused):
            path.write_text("new version", encoding="utf8")
            return {"status": "found", "text": "not current"}

        with patch.object(files, "parse", side_effect=change):
            self.assertEqual(self.tool("read", book=self.book()), {"status": "changed"})

    def test_delayed_read_cannot_overwrite_another_book_selection(self):
        self.write("a.md", "one")
        self.write("b.md", "two")
        a, b = self.book("a.md"), self.book("b.md")
        other = Books(self.data)
        self.addCleanup(other.close)
        parse = files.parse

        def select_other(*args):
            other.tool(dict(action="select", book=b), **WHO)
            return parse(*args)

        with patch.object(files, "parse", side_effect=select_other):
            self.assertEqual(self.tool("read", book=a)["status"], "changed")
        self.assertEqual(self.tool("progress")["book"], b)
        self.assertIsNone(self.tool("progress", book=a)["number"])

    def test_pause_during_extraction_close_and_restore(self):
        self.write("boat.md", LINE)
        book = self.book()
        pause = self.data / "PAUSE"
        parse = files.parse

        def pause_now(*args):
            pause.touch()
            return parse(*args)

        with patch.object(files, "parse", side_effect=pause_now):
            self.assertEqual(self.tool("read", book=book), {"status": "changed"})
        self.assertEqual(self.tool("list"), {"status": "unavailable"})
        self.assertFalse(self.books.quote(f"“{LINE}”", **WHO))
        self.assertFalse(self.books.is_listed("boat.md", book))
        pause.unlink()
        self.assertEqual(self.tool("progress", book=book)["number"], None)
        self.assertEqual(self.tool("read", book=book)["text"], LINE)
        self.books.close()
        self.assertFalse(self.books.quote(f"“{LINE}”", **WHO))
        self.assertEqual(self.tool("continue"), {"status": "unavailable"})

    def test_corrupt_archive_timeout_then_healthy_recovery(self):
        self.write("a.epub", "not a zip")
        self.write("b.txt", "healthy")
        with ZipFile(self.folder / "c.docx", "w") as book:
            book.writestr("word/document.xml", "<!DOCTYPE doc><doc><p>unreadable</p></doc>")
        for name in ("a.epub", "c.docx"):
            self.assertEqual(self.tool("read", book=self.book(name)), {"status": "unreadable_or_timeout"})
        with patch.object(files, "parse", side_effect=subprocess.TimeoutExpired("parser", 3)):
            self.assertEqual(self.tool("read", book=self.book("b.txt")), {"status": "unreadable_or_timeout"})
        self.assertEqual(self.tool("read", book=self.book("b.txt"))["text"], "healthy")

    def test_schema_independent_and_refusals_outside_quote(self):
        schema = self.books.schema()
        self.assertEqual(schema["name"], "read_book")
        schema["inputSchema"]["properties"].clear()
        self.assertTrue(self.books.schema()["inputSchema"]["properties"])
        for text in ("Don't spoil it, read page 43", "Don't tell me the ending. Look at chapter two.",
                     "Don't check the weather, read the book.", "I don't, so read page 43.",
                     "这个人不是想放弃吧？", "别剧透，查一下第43页", "《纸船》里‘别读我的信’是什么意思？",
                     "我不想看剧透，只帮我读到第三章为止", "不要漏看这一段，帮我查一下原文"):
            self.assertTrue(self.books.allowed(text), text)
        for text in ("Don't read page 43", "Don't, under any circumstances, open the book",
                     "Don't ever, under any circumstances, read page 43.", "Don't check the book",
                     "Never check my library", "Avoid checking page 43.", "Do not consult my library, just answer.",
                     "Never use the library", "别查书，聊聊你自己的想法", "不要访问书库", "只凭记忆回答",
                     "我不想看这本书", "别看剧透，也不要去查书库", "不想看剧透，别读原文"):
            self.assertFalse(self.books.allowed(text), text)


class Quotation(Example):
    def context(self, prompt):
        value = self.books.quote(prompt, **WHO)
        return json.loads(value)["reading_passage"] if value else None

    def test_natural_progress_and_separate_choices(self):
        self.write("水面.md", "序。纸船沿着，月光漂向远方。保密结局。")
        for query in ("我刚刚读到了《水面》里的这句话：纸船沿着月光漂向远方，你怎么看？",
                      "书中写道：纸船沿着月光漂向远方，这句话是什么意思？",
                      "我读到「纸船沿着」、「月光漂向远方」。",
                      "“纸船沿着月光漂向远方”里的“月光”是什么意思？",
                      "《水面》里‘月光漂向远方’怎么理解？"):
            with self.subTest(query=query):
                self.assertEqual(self.context(query),
                                 dict(title="水面.md", through_quote="序。纸船沿着，月光漂向远方"))
        for rejected in ("“纸船”是什么？", "我读到“序言”，朋友说“纸船沿着月光漂向远方”",
                         "我读到“纸船沿着”，另一个人说“保密结局”", "我读到纸船，朋友说“保密结局”",
                         f"别查书，《水面》里的“{LINE}”", "我读到第 43 页了，你怎么看？"):
            self.assertIsNone(self.context(rejected), rejected)
        self.assertEqual(self.tool("progress")["status"], "list_again")

    def test_seventh_book_corrupt_epub_and_late_duplicate(self):
        for i in range(6):
            self.write(f"{i}.txt", "无关材料")
        self.write("7.md", "序。" + LINE + "。不可见")
        self.write("8.epub", "not a zip")
        self.assertEqual(self.context(f"“{LINE}”怎么理解？"), dict(title="7.md", through_quote="序。" + LINE))
        self.write("9.markdown", LINE)
        self.assertIsNone(self.context(f"“{LINE}”怎么理解？"))
        self.assertEqual(self.context(f"《9》里“{LINE}”")["title"], "9.markdown")
        self.write("9.markdown", LINE + "。" + LINE)
        self.assertIsNone(self.context(f"《9》里“{LINE}”"))

    def test_epub_casefold_and_excerpt_boundary(self):
        make_epub(self.folder / "水面.epub", "<p>" + "甲"*1000 + "Straße。后文</p>")
        self.assertEqual(self.context("《水面》里“STRASSE”")["through_quote"], "甲"*894 + "Straße")
        self.assertIsNone(self.context("《水面》里“甲甲”"))

    def test_partial_scan_never_returns_a_spurious_unique_match(self):
        self.write("1.md", LINE)
        self.write("2.md", "其他")
        question = f"“{LINE}”"
        for failure in (subprocess.TimeoutExpired("parser", 3), OSError(), ValueError()):
            with patch.object(files, "parse", side_effect=[LINE, failure]):
                self.assertIsNone(self.context(question))
        with patch.object(quotes, "SEARCH_BYTES", len(LINE.encode())):
            self.assertIsNone(self.context(question))
        with patch.object(quotes, "SEARCH_SECONDS", 0):
            self.assertIsNone(self.context(question))
        with patch.object(files.Entry, "current", return_value=False):
            self.assertIsNone(self.context(question))
        entry = files._entry

        def deny_one(root, name):
            if name == "2.md":
                raise PermissionError
            return entry(root, name)

        with patch.object(files, "_entry", side_effect=deny_one):
            self.assertIsNone(self.context(question))
            self.assertEqual(self.context("《1》里" + question)["title"], "1.md")

        def mutate(item, *args, **kwargs):
            if item.title == "2.md":
                self.write("3.md", LINE)
                return None
            return LINE

        with patch.object(files, "parse", side_effect=mutate):
            self.assertIsNone(self.context(question))

    def test_pause_ends_quote_scan_before_opening_more_books(self):
        self.write("1.md", LINE)
        self.write("2.md", "下一本")

        def stop(*args, **kwargs):
            (self.data/"PAUSE").touch()
            return LINE

        with patch.object(files, "parse", side_effect=stop) as parse:
            self.assertIsNone(self.context("我读到第 43 页了，这段到底是什么意思？"))
            parse.assert_not_called()
            self.assertIsNone(self.context(f"“{LINE}”"))
            parse.assert_called_once()


class Solitude(Example):
    def test_preview_chain_advances_only_after_commit_and_survives_restart(self):
        path = self.write("boat.md", "甲"*3500 + "乙"*3500 + "最后一段")
        book = self.book()
        first = self.books.preview(book, **WHO)
        second = self.books.preview(book, after=first["source"], **WHO)
        self.assertEqual((first["number"], second["number"]), (1, 2))
        self.assertEqual(self.tool("list", mode="solitude")["books"][0]["number"], 1)
        self.assertFalse(self.books.commit(book, first["source"], **WHO))
        self.assertFalse(self.books.commit(book, second["source"], **dict(WHO, session="unrelated")))
        self.assertTrue(self.books.commit(book, second["source"], **WHO))
        self.assertFalse(self.books.commit(book, second["source"], **WHO))
        info = path.stat()
        original = [str(self.folder), path.name, info.st_ino, info.st_size, info.st_mtime_ns]
        token = sha256(json.dumps(original).encode()).hexdigest()
        self.assertEqual(second["source"], f"{token}:{sha256(path.read_bytes()).hexdigest()}:1")
        self.assertTrue(self.books.current(path.name, second["source"]))
        self.books.close()
        self.books = Books(self.data)
        self.addCleanup(self.books.close)
        user = dict(WHO, session="after restart")
        self.assertEqual(self.tool("list", mode="solitude", who=user)["books"][0]["number"], 3)
        last = self.tool("continue", mode="solitude", book=book, who=user)
        self.assertEqual((last["text"], last["next"]), ("最后一段", None))
        self.assertEqual(self.tool("list", mode="solitude")["books"], [])
        self.assertEqual(self.tool("list")["books"][0]["number"], 1)
        path.unlink()
        self.assertFalse(self.books.current(path.name, second["source"]))
        self.assertFalse(self.books.is_listed(path.name, book))

    def test_interrupted_or_stale_drafts_cannot_skip_text(self):
        path = self.write("boat.md", "A"*3500 + "second")
        book = self.book()
        first = self.books.preview(book, **WHO)
        self.assertEqual(self.books.preview(book, **WHO)["number"], 1)
        other = Books(self.data)
        self.addCleanup(other.close)
        other.tool(dict(action="continue", book=book), mode="solitude", **WHO)
        self.assertEqual(self.books.preview(book, after=first["source"], **WHO)["status"], "changed")
        self.assertFalse(self.books.commit(book, first["source"], **WHO))
        second = self.books.preview(book, **WHO)
        self.assertEqual(second["text"], "second")
        pause = self.data / "PAUSE"
        pause.touch()
        self.assertFalse(self.books.commit(book, second["source"], **WHO))
        pause.unlink()
        self.assertFalse(self.books.commit(book, second["source"], **WHO))
        second = self.books.preview(book, **WHO)
        path.write_text("A replacement", encoding="utf8")
        self.assertFalse(self.books.commit(book, second["source"], **WHO))
        self.assertFalse(self.books.current(path.name, first["source"]))
        self.assertEqual(self.tool("list", mode="solitude")["books"][0]["number"], 1)

    def test_retry_once_from_last_checkpoint_after_other_healthy_books(self):
        path = self.write("a.md", "甲"*3500 + "乙")
        self.write("b.md", "丙")
        a, b = self.book("a.md"), self.book("b.md")
        self.tool("continue", book=a, mode="solitude")
        with patch.object(files, "parse", side_effect=ValueError):
            self.assertEqual(self.books.preview(a, **WHO)["status"], "unreadable_or_timeout")
        self.assertEqual([item["book"] for item in self.tool("list", mode="solitude")["books"]], [b])
        self.tool("continue", book=b, mode="solitude")
        retry = self.tool("list", mode="solitude")["books"][0]
        self.assertEqual((retry["retry"], retry["number"]), (True, 2))
        with patch.object(files, "parse", side_effect=ValueError) as parse:
            self.books.preview(a, **WHO)
            self.books.preview(a, **WHO)
            self.assertEqual(parse.call_count, 1)
        self.assertFalse(self.tool("list", mode="solitude")["books"])
        path.write_text("替换版本", encoding="utf8")
        self.assertNotEqual(self.book(mode="solitude"), a)

    def test_long_private_shelf_keeps_a_continuation_on_the_first_page(self):
        self.write("z.md", "甲"*3500 + "下一段")
        book = self.book()
        self.tool("continue", book=book, mode="solitude")
        for index in range(51):
            self.write(f"{index}.md", "未读")
        first = self.tool("list", mode="solitude")
        second = self.tool("list", mode="solitude", number=first["next"])
        self.assertEqual(first["books"][0]["book"], book)
        self.assertEqual(len({row["book"] for row in first["books"] + second["books"]}), 52)

    @skipUnless(find_spec("PIL"), "Pillow is supplied with the optional extension")
    def test_images_first_frame_only_in_private_reading(self):
        from PIL import Image
        Image.new("RGB", (48, 48), "red").save(
            self.folder/"animation.gif", save_all=True, append_images=[Image.new("RGB", (48, 48), "blue")])
        self.assertFalse(self.tool("list")["books"])
        book = self.book(mode="solitude")
        self.assertEqual(self.tool("read", book=book)["status"], "list_again")
        result = self.books.preview(book, **WHO)
        self.assertIsNone(result["next"])
        head, raw = result["image"].split(",", 1)
        self.assertEqual(head, "data:image/jpeg;base64")
        with Image.open(BytesIO(base64.b64decode(raw))) as frame:
            self.assertGreater(frame.getpixel((1, 1))[0], 200)
            self.assertLess(frame.getpixel((1, 1))[2], 20)

    @skipUnless(find_spec("PIL") and find_spec("pypdfium2"), "Extension PDF dependencies")
    def test_image_only_pdf_is_exhausted_without_rasterizing(self):
        from PIL import Image
        Image.new("RGB", (30, 30)).save(self.folder/"scan.pdf")
        result = self.books.preview(self.book(), **WHO)
        self.assertEqual((result["status"], result["text"], result["image"]), ("no_text", "", None))
        self.assertEqual(self.tool("list", mode="solitude")["books"], [])
