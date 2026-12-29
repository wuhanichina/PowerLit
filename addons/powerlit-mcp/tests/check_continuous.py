"""Offline continuous reading against the M14 fragment numbering and raw text."""

import json
import unittest
import zlib
from concurrent.futures import ThreadPoolExecutor

from powerlit_mcp.catalog.continuous import page
from powerlit_mcp.catalog.ingest import unpack
from powerlit_mcp.catalog.reader import parsed
from powerlit_mcp.chunker import spans
from powerlit_mcp.source import Material, canonical, digest

PID = digest(b"synthetic")
VER = digest(b"edition")
TOKEN = digest(canonical([1, PID, "original", VER]))


def doc(text, pages=None):
    return {"text": text, "pages": pages or {}}


class Continuous(unittest.TestCase):
    def read_all(self, document, limit):
        text = document["text"]
        checksum = digest(text.encode())
        start = 0
        chunks, locations = [], []
        while True:
            result = page(document, PID, VER, start, limit)
            self.assertLessEqual(len(canonical(result)), 850 * 1024)
            self.assertLessEqual(len(json.dumps(result)), 850 * 1024)
            a, b = result["char_range"]
            self.assertEqual(a, start)
            self.assertTrue(a < b <= min(a + limit, len(text)))
            self.assertEqual(result["total_chars"], len(text))
            self.assertEqual(result["text"], text[a:b])
            self.assertEqual(result["text_sha256"], checksum)
            self.assertEqual(result["chunk_sha256"], digest(text[a:b].encode()))
            self.assertIs(result["done"], b == len(text))
            chunks.append(result["text"])
            cursor = a
            for row in result["locations"]:
                lo, hi = row["char_range"]
                self.assertTrue(cursor <= lo < hi <= b)
                self.assertFalse(text[cursor:lo].strip())
                cursor = hi
                if locations and locations[-1]["part"] == row["part"]:
                    last = locations[-1]
                    self.assertEqual(last["char_range"][1], lo)
                    self.assertEqual(last, row | {"char_range": last["char_range"]})
                    last["char_range"][1] = hi
                else:
                    locations.append(row)
            self.assertFalse(text[cursor:b].strip())
            if result["done"]:
                break
            start = b
        self.assertEqual("".join(chunks), text)
        return len(chunks), locations

    def test_m14_fidelity_including_overlaps_and_references(self):
        body = (
            "  \t  负荷e\u0301🌍\r\n \t\r\n# 系统运行\r\n"
            + "电力\t" * 1400
            + "\n## Results\n\n图 1\n\n # 说明\n\n"
            + "z" * 1601
            + "\n\n# References\n\n[1] 合成引文\n\n 最后一个字符。 \t\n"
        )
        packed = zlib.compress(canonical(doc(body, {"1": 3, "3": 5, "4": 8})))
        document = unpack(packed)
        old = list(parsed(packed, {"paper_id": PID, "version": VER}, None))
        expected = []
        previous = 0
        material = Material("original", body, VER, {})
        for i, (par, heading, _, lo, hi, _) in enumerate(spans(material), 1):
            loc = {
                "part": i,
                "paragraph": par,
                "section": heading or "Body",
                "page": document["pages"].get(str(i)),
                "char_range": [max(previous, lo), hi],
                "fragment_id": f"{TOKEN}.{i}",
            }
            expected.append(loc)
            if i <= len(old):
                old_entry = old[i - 1]
                self.assertEqual(old_entry["char_range"], [lo, hi])
                for key in ("part", "paragraph", "section", "page", "fragment_id"):
                    self.assertEqual(loc[key], old_entry[key])
            previous = hi
        self.assertGreater(len(expected), len(old))
        for limit in (65536, 1600, 1493, 127):
            self.assertEqual(self.read_all(document, limit)[1], expected)

    def test_unicode_and_unmapped_whitespace(self):
        self.read_all(doc("\n 甲\r\n\r\n🌍e\u0301\t\n \n"), 1)
        self.assertEqual(self.read_all(doc("\r\n \t\n\n"), 2)[1], [])
        end = page(doc("甲乙"), PID, VER, 2, 8)
        self.assertTrue(end["done"])
        self.assertEqual((end["char_range"], end["locations"], end["text"]), ([2, 2], [], ""))

    def test_large_pages_shrink_without_truncation(self):
        for text in ("a\n\n" * 2500, "# " + "🌍" * 240 + "\n\n" + "🌍\n\n" * 2500):
            pages, locations = self.read_all(doc(text), 65536)
            self.assertGreater(pages, 1)
            self.assertEqual(len(locations), text.count("\n\n"))
        self.read_all(doc("🌍" * 65536 + "\x00" * 65536), 65536)

    def test_random_access_on_window_boundaries(self):
        document = doc("甲" * 4600)
        for start, part in ((1600, 2), (1440, 1), (3040, 3), (1599, 1), (4480, 4), (0, 1)):
            result = page(document, PID, VER, start, 1)
            self.assertEqual(result["locations"][0]["part"], part)
            self.assertEqual(result["locations"][0]["char_range"], [start, start + 1])

    def test_coincident_text_does_not_reuse_id_or_page_map(self):
        text = "# 分析\n\n" + "A\n\n" * 1000

        def read(n):
            pid = digest(str(n).encode())
            part = (n * 337) % 1000 + 2
            start = len("# 分析\n\n") + (part - 2) * 3
            result = page(doc(text, {str(part): n}), pid, VER, start, 1)
            token = digest(canonical([1, pid, "original", VER]))
            loc = result["locations"][0]
            self.assertEqual((loc["fragment_id"], loc["page"]), (f"{token}.{part}", n))

        with ThreadPoolExecutor(4) as pool:
            list(pool.map(read, range(1, 81)))

    def test_reject_invalid_offsets_and_limits(self):
        for start, limit in ((True, 2), (-1, 3), (5, 1), (0, 65537), (0, False), (0, 1.5), (0, 0)):
            with self.assertRaises(ValueError):
                page(doc("test"), PID, VER, start, limit)


if __name__ == "__main__":
    unittest.main()
