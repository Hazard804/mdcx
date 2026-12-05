"""日志中枢的单元测试。

重点覆盖三件事:
1. 文本解析: 级别推断、番号提取、富文本清洗;
2. 环形缓冲: 行数/字符双上限淘汰、多通道隔离、seq 增量与落后重置;
3. 落盘: 后台 sink 的批量写入与轮转。
"""

import threading

import pytest

from mdcx.models.log_hub import (
    CHANNEL_MAIN,
    CHANNEL_NET,
    CHANNEL_REQUEST,
    LEVEL_DEBUG,
    LEVEL_ERROR,
    LEVEL_INFO,
    LEVEL_SUCCESS,
    LEVEL_WARN,
    MAX_LINE_CHARS,
    LogFileSink,
    LogHub,
    clean_rich_text,
    extract_number,
    infer_level,
    parse_log_line,
)


@pytest.fixture
def hub():
    return LogHub(max_lines=1000, max_chars=100_000)


class TestParse:
    def test_infer_level_by_icon(self):
        assert infer_level(" 🔴 [Failed] Reason: timeout") == LEVEL_ERROR
        assert infer_level(" ⚠ 字段缺失") == LEVEL_WARN
        assert infer_level(" ✅ 已保存 NFO") == LEVEL_SUCCESS
        assert infer_level(" 🕷 开始刮削 ABP-123") == LEVEL_INFO

    def test_infer_level_by_keyword(self):
        assert infer_level("Traceback (most recent call last):") == LEVEL_ERROR
        assert infer_level("Error: connection reset") == LEVEL_ERROR
        assert infer_level("warning: retry") == LEVEL_WARN

    def test_extract_number_skips_url(self):
        assert extract_number(" 🕷 开始刮削 ABP-123.mp4") == "ABP-123"
        assert extract_number("搜索 https://javdb.com/v/AbCd123") == ""
        assert extract_number("FC2-PPV-1234567") == ""
        assert extract_number("没有番号的一行") == ""

    def test_clean_rich_text_keeps_link_text(self):
        assert clean_rich_text('<a href="https://a.com/x">下载新版本</a>') == "下载新版本 https://a.com/x"
        assert clean_rich_text('<a href="https://a.com/x">https://a.com/x</a>') == "https://a.com/x"
        assert clean_rich_text("<span>a &amp; b</span>") == "a & b"
        # 正文里的尖括号不能被当成标签吃掉
        assert clean_rich_text("等待 <timeout> 秒") == "等待 <timeout> 秒"

    def test_clean_rich_text_strips_control_chars(self):
        assert clean_rich_text("a\x00b\x01c\td") == "abc\td"

    def test_parse_log_line_roundtrip(self):
        record = parse_log_line("2026-12-01 20:30:15 [ERROR  ] 🔴 请求超时 ABP-123")
        assert record is not None
        assert record.level == LEVEL_ERROR
        assert record.text == "🔴 请求超时 ABP-123"
        assert record.source == "ABP-123"
        assert record.clock == "20:30:15"

    def test_parse_log_line_rejects_plain_text(self):
        assert parse_log_line("随便一行没有时间戳") is None
        assert parse_log_line("") is None

    def test_parse_log_line_unknown_level_falls_back(self):
        record = parse_log_line("2026-12-01 20:30:15 [WEIRD  ] x")
        assert record is not None and record.level == LEVEL_INFO


class TestRingBuffer:
    def test_split_lines_and_skip_blank(self, hub):
        assert hub.write(CHANNEL_MAIN, "第一行\n\n第二行\n   \n第三行") == 3
        records, last, dropped = hub.snapshot(CHANNEL_MAIN, -1)
        assert [record.text for record in records] == ["第一行", "第二行", "第三行"]
        assert last == 2 and dropped == 0

    def test_empty_text_is_ignored(self, hub):
        assert hub.write(CHANNEL_MAIN, "") == 0
        assert hub.write(CHANNEL_MAIN, None) == 0
        assert hub.write(CHANNEL_MAIN, "   \n  ") == 0
        assert hub.stats(CHANNEL_MAIN)["active"] == 0

    def test_long_line_is_truncated(self, hub):
        hub.write(CHANNEL_MAIN, "x" * (MAX_LINE_CHARS + 500))
        records, _last, _dropped = hub.snapshot(CHANNEL_MAIN, -1)
        assert len(records[0].text) < MAX_LINE_CHARS + 40
        assert "超长内容已截断" in records[0].text

    def test_default_level_downgrades_block_but_keeps_warn_error(self, hub):
        """详情块整体降为 DEBUG, 但块内的告警与错误必须保留原级别。

        单文件详情块会一次写入几十行过程信息, 靠这个规则才能让「警告以上」
        过滤出真正的问题, 又不至于把整块内容丢掉。
        """
        hub.write(
            CHANNEL_MAIN,
            " ✅ 封面完成 (0.4s)\n    普通细节\n ⚠️ 缩略图下载失败\n ❌ 失败原因: 超时",
            default_level=LEVEL_DEBUG,
        )
        records, _last, _dropped = hub.snapshot(CHANNEL_MAIN, -1)
        assert [record.level for record in records] == [
            LEVEL_DEBUG,
            LEVEL_DEBUG,
            LEVEL_WARN,
            LEVEL_ERROR,
        ]

    def test_explicit_level_overrides_every_line(self, hub):
        """level 是强制级别, 用于异常堆栈: 整块都必须是 ERROR。"""
        hub.write(CHANNEL_MAIN, " ✅ 完成\n普通行", level=LEVEL_ERROR)
        records, _last, _dropped = hub.snapshot(CHANNEL_MAIN, -1)
        assert all(record.level == LEVEL_ERROR for record in records)

    def test_max_lines_evicts_oldest(self):
        hub = LogHub(max_lines=10, max_chars=10**9)
        for i in range(25):
            hub.write(CHANNEL_MAIN, f"line {i}")
        stats = hub.stats(CHANNEL_MAIN)
        assert stats["active"] == 10
        assert stats["dropped"] == 15
        records, last, _ = hub.snapshot(CHANNEL_MAIN, -1)
        assert records[0].text == "line 15"
        assert records[-1].text == "line 24"
        assert last == 24

    def test_max_chars_evicts_oldest(self):
        hub = LogHub(max_lines=10_000, max_chars=100)
        for i in range(50):
            hub.write(CHANNEL_MAIN, f"{i:02d}" + "x" * 18)  # 每行 20 字符
        stats = hub.stats(CHANNEL_MAIN)
        assert stats["active"] <= 5
        assert stats["chars"] <= 100
        assert stats["dropped"] > 0

    def test_channels_are_isolated(self, hub):
        hub.write(CHANNEL_MAIN, "主日志")
        hub.write(CHANNEL_REQUEST, "请求日志")
        hub.write(CHANNEL_NET, "网络日志")
        assert hub.stats(CHANNEL_MAIN)["active"] == 1
        assert hub.stats(CHANNEL_REQUEST)["active"] == 1
        assert hub.stats(CHANNEL_NET)["active"] == 1

    def test_snapshot_incremental(self, hub):
        hub.write(CHANNEL_MAIN, "a")
        records, last, _ = hub.snapshot(CHANNEL_MAIN, -1)
        assert len(records) == 1 and last == 0
        hub.write(CHANNEL_MAIN, "b")
        records, last, _ = hub.snapshot(CHANNEL_MAIN, last)
        assert [record.text for record in records] == ["b"]
        assert last == 1
        extra, last_again, _ = hub.snapshot(CHANNEL_MAIN, last)
        assert extra == [] and last_again == last

    def test_snapshot_recovers_after_eviction(self):
        hub = LogHub(max_lines=5, max_chars=10**9)
        for i in range(30):
            hub.write(CHANNEL_MAIN, f"line {i}")
        # 视图水位停在很早的位置, 应自动从当前最旧记录继续, 而不是抛错
        records, last, dropped = hub.snapshot(CHANNEL_MAIN, 0)
        assert len(records) == 5
        assert records[0].text == "line 25"
        assert last == 29
        assert dropped == 25

    def test_clear_resets_channel(self, hub):
        hub.write(CHANNEL_MAIN, "a\nb")
        hub.clear(CHANNEL_MAIN)
        assert hub.stats(CHANNEL_MAIN)["active"] == 0
        records, last, _ = hub.snapshot(CHANNEL_MAIN, -1)
        assert records == [] and last == -1

    def test_concurrent_writes_keep_all_lines(self, hub):
        def worker(tag: str):
            for i in range(200):
                hub.write(CHANNEL_MAIN, f"{tag}-{i}")

        threads = [threading.Thread(target=worker, args=(f"t{n}",)) for n in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        records, last, _ = hub.snapshot(CHANNEL_MAIN, -1)
        assert len(records) == 800
        assert last == 799
        assert len({record.seq for record in records}) == 800


class TestFileSink:
    def test_flush_writes_and_rotates(self, tmp_path):
        hub = LogHub()
        sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_MAIN,), max_bytes=120)
        sink.interval = 0.01

        for i in range(20):
            hub.write(CHANNEL_MAIN, f"line {i} " + "y" * 40)
        sink.flush()
        sink.flush()

        files = sorted(tmp_path.glob("*.txt"))
        assert files, "sink 应至少产出一个日志文件"
        content = "".join(path.read_text(encoding="utf-8") for path in files)
        assert "line 0" in content
        assert "line 19" in content
        sink.stop()

    def test_stop_flushes_remaining(self, tmp_path):
        hub = LogHub()
        sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_MAIN,), max_bytes=10**6)
        sink.start()
        hub.write(CHANNEL_MAIN, "退出前最后一行")
        sink.stop()

        content = "".join(path.read_text(encoding="utf-8") for path in tmp_path.glob("*.txt"))
        assert "退出前最后一行" in content

    def test_channels_write_separate_files(self, tmp_path):
        hub = LogHub()
        sink = LogFileSink(tmp_path, hub)
        hub.write(CHANNEL_MAIN, "主日志一行")
        hub.write(CHANNEL_REQUEST, "请求日志一行")
        hub.write(CHANNEL_NET, "网络日志一行")
        sink.flush()

        main_file = sink.files(CHANNEL_MAIN)[0]
        request_file = sink.files(CHANNEL_REQUEST)[0]
        net_file = sink.files(CHANNEL_NET)[0]
        assert len({main_file, request_file, net_file}) == 3
        main_text = main_file.read_text(encoding="utf-8")
        assert "主日志一行" in main_text
        assert "请求日志一行" not in main_text
        assert "请求日志一行" in request_file.read_text(encoding="utf-8")

    def test_iter_lines_reads_back_in_order(self, tmp_path):
        hub = LogHub()
        sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_MAIN,), max_bytes=200)
        for i in range(30):
            hub.write(CHANNEL_MAIN, f"line {i}")
            if i % 5 == 0:
                sink.flush()
        sink.flush()

        lines = list(sink.iter_lines(CHANNEL_MAIN))
        assert len(lines) == 30
        assert "line 0" in lines[0]
        assert "line 29" in lines[-1]
        # 轮转后仍按写入顺序读回
        assert len(sink.files(CHANNEL_MAIN)) > 1

    def test_flushed_seq_tracks_progress(self, tmp_path):
        hub = LogHub()
        sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_MAIN,))
        assert sink.flushed_seq(CHANNEL_MAIN) == -1
        hub.write(CHANNEL_MAIN, "a")
        sink.flush()
        assert sink.flushed_seq(CHANNEL_MAIN) == 0

    def test_prune_keeps_current_run_and_limits_history(self, tmp_path):
        # 造 3 个历史运行的文件, 上限 2 时应删掉最旧的一个
        for name in ("2000-01-01-00-00-00.txt", "2000-01-02-00-00-00.txt", "2000-01-03-00-00-00.txt"):
            (tmp_path / name).write_text("old\n", encoding="utf-8")

        hub = LogHub()
        sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_MAIN,), max_history=2)
        hub.write(CHANNEL_MAIN, "new")
        sink.flush()

        names = sorted(path.name for path in tmp_path.glob("*.txt"))
        assert any(name.startswith(sink._run_stamp) for name in names), "本次运行的文件必须保留"
        assert len([name for name in names if name.startswith("2000-")]) == 2


class TestPageIndex:
    """分页浏览依赖的稀疏索引: 行号必须与文件内容严格对齐。"""

    @staticmethod
    def _fill(sink, hub, blocks: int, lines_per_block: int = 37) -> int:
        for block in range(blocks):
            lines = [f"row-{block * lines_per_block + i:05d} X" for i in range(lines_per_block)]
            hub.write(CHANNEL_MAIN, "\n".join(lines))
            if block % 7 == 0:  # 多次 flush, 让块边界与锚点边界错开
                sink.flush()
        sink.flush()
        return blocks * lines_per_block

    def test_count_lines_matches_content(self, tmp_path):
        hub = LogHub()
        sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_MAIN,), max_bytes=60_000)
        total = self._fill(sink, hub, 120)
        assert sink.count_lines(CHANNEL_MAIN) == total
        actual = sum(path.read_bytes().count(b"\n") for path in sink.files(CHANNEL_MAIN))
        assert actual == total

    def test_file_is_written_as_lf(self, tmp_path):
        """二进制写入: 偏移按字节计, 不能被 Windows 的 CRLF 转换打乱。"""
        hub = LogHub()
        sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_MAIN,))
        hub.write(CHANNEL_MAIN, "a\nb")
        sink.flush()
        raw = sink.files(CHANNEL_MAIN)[0].read_bytes()
        assert b"\r\n" not in raw
        assert sink._offsets[CHANNEL_MAIN] == len(raw)

    def test_anchor_points_to_exact_line(self, tmp_path):
        hub = LogHub()
        sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_MAIN,), max_bytes=60_000)
        self._fill(sink, hub, 300)
        anchors = sink._anchors[CHANNEL_MAIN]
        assert len(anchors) >= 2, "跨过一万行后必须产生新锚点"
        assert all(anchors[i][0] < anchors[i + 1][0] for i in range(len(anchors) - 1))

        files = sink.files(CHANNEL_MAIN)
        for line_no, file_index, offset in anchors:
            with open(files[file_index], "rb") as handle:
                handle.seek(offset)
                first = handle.readline().decode("utf-8")
            assert f"row-{line_no:05d}" in first, f"锚点 {line_no} 指向了错误位置"

    def test_read_page_at_boundaries(self, tmp_path):
        hub = LogHub()
        sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_MAIN,), max_bytes=60_000)
        total = self._fill(sink, hub, 300)

        rows = sink.read_page(0, total, CHANNEL_MAIN)
        assert len(rows) == total
        assert all(f"row-{index:05d}" in row.text for index, row in enumerate(rows))

        for start, count in ((0, 1), (9999, 3), (10000, 2), (total - 1, 5), (-5, 3)):
            page = sink.read_page(start, count, CHANNEL_MAIN)
            assert page, f"start={start} 应读到记录"
            expected = max(0, start)
            assert f"row-{expected:05d}" in page[0].text, f"start={start} 定位错位"

        assert sink.read_page(total, 5, CHANNEL_MAIN) == []
        assert sink.read_page(0, 0, CHANNEL_MAIN) == []

    def test_read_page_without_data(self, tmp_path):
        hub = LogHub()
        sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_MAIN,))
        assert sink.count_lines(CHANNEL_MAIN) == 0
        assert sink.read_page(0, 100, CHANNEL_MAIN) == []

    def test_search_returns_global_line_numbers(self, tmp_path):
        hub = LogHub()
        sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_MAIN,), max_bytes=60_000)
        self._fill(sink, hub, 300)

        hits = sink.search("row-00100", CHANNEL_MAIN)
        assert hits == [100]
        # 命中后续行号能直接读出同一行
        assert "row-00100" in sink.read_page(hits[0], 1, CHANNEL_MAIN)[0].text

        assert sink.search("", CHANNEL_MAIN) == []
        assert sink.search("根本不存在的关键字", CHANNEL_MAIN) == []

    def test_search_respects_limit(self, tmp_path):
        hub = LogHub()
        sink = LogFileSink(tmp_path, hub, channels=(CHANNEL_MAIN,))
        hub.write(CHANNEL_MAIN, "\n".join(f"hit {i}" for i in range(100)))
        sink.flush()
        assert len(sink.search("hit", CHANNEL_MAIN, limit=10)) == 10

    def test_prune_respects_byte_quota(self, tmp_path):
        for index in range(4):
            (tmp_path / f"2000-01-0{index + 1}-00-00-00.txt").write_text("x" * 1000, encoding="utf-8")

        hub = LogHub()
        sink = LogFileSink(
            tmp_path,
            hub,
            channels=(CHANNEL_MAIN,),
            max_history=100,
            max_history_bytes=2500,
        )
        hub.write(CHANNEL_MAIN, "new")
        sink.flush()

        kept = list(tmp_path.glob("2000-*.txt"))
        assert len(kept) == 2, "按字节配额应只留下两个历史文件"
        assert sink._run_stamp in [path.stem for path in tmp_path.glob("*.txt")]
