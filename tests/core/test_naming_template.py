from pathlib import Path

import pytest

from mdcx.config.manager import manager
from mdcx.core.file import _generate_file_name, _get_folder_path
from mdcx.core.naming import NameRenderOptions, NamingTarget, render_name
from mdcx.models.types import CrawlersResult, FileInfo


def _build_file_info() -> FileInfo:
    file_info = FileInfo.empty()
    file_info.number = "ABC-123"
    file_info.file_path = Path("D:/Media/Input/ABC-123.mp4")
    file_info.folder_path = file_info.file_path.parent
    file_info.file_name = "ABC-123"
    file_info.definition = "1080P"
    return file_info


def _build_result() -> CrawlersResult:
    result = CrawlersResult.empty()
    result.number = "ABC-123"
    result.title = "中文标题"
    result.originaltitle = "Original Title"
    result.release = "2024-01-02"
    result.letters = "ABC"
    return result


def test_empty_field_does_not_remove_user_written_wrappers():
    file_info = _build_file_info()
    result = _build_result()
    result.studio = ""

    rendered = render_name(
        "{{ number }} ({{ filename }}) [{{ studio }}], {{ originaltitle }}, {{ definition }}",
        file_info,
        result,
        NameRenderOptions(target=NamingTarget.FILE),
    )

    assert rendered.text == "ABC-123 (ABC-123) [], Original Title, 1080P"


def test_jinja_if_segment_is_rendered_only_when_field_has_value():
    file_info = _build_file_info()
    result = _build_result()

    rendered_empty = render_name(
        "{{ number }}{% if studio %} [{{ studio }}]{% endif %}",
        file_info,
        result,
        NameRenderOptions(target=NamingTarget.FILE),
    )
    result.studio = "Studio A"
    rendered_present = render_name(
        "{{ number }}{% if studio %} [{{ studio }}]{% endif %}",
        file_info,
        result,
        NameRenderOptions(target=NamingTarget.FILE),
    )

    assert rendered_empty.text == "ABC-123"
    assert rendered_present.text == "ABC-123 [Studio A]"


def test_unknown_template_field_raises_clear_error():
    file_info = _build_file_info()
    result = _build_result()

    with pytest.raises(Exception, match="studioo"):
        render_name(
            "{{ number }} {{ studioo }}",
            file_info,
            result,
            NameRenderOptions(target=NamingTarget.FILE),
        )


def test_number_title_duplicate_is_collapsed_for_media_title():
    file_info = _build_file_info()
    result = _build_result()
    result.title = "ABC-123"

    rendered = render_name(
        "[{{ number }}]{% if title and title != number %}{{ title }}{% endif %}",
        file_info,
        result,
        NameRenderOptions(target=NamingTarget.NFO_TITLE),
    )

    assert rendered.text == "[ABC-123]"


def test_nfo_title_uses_base_number_while_file_name_uses_unique_number():
    """标题模板带番号时展示基础番号（如 EvilAngel.26.11.09），文件名仍用唯一番号避免撞路径."""
    file_info = _build_file_info()
    result = _build_result()
    result.number = "EvilAngel.26.11.09.ChloeAmourDpThreesome"
    result.base_number = "EvilAngel.26.11.09"
    result.title = "Chloe Amour DP Threesome"

    file_rendered = render_name("{{ number }}", file_info, result, NameRenderOptions(target=NamingTarget.FILE))
    title_rendered = render_name(
        "[{{ number }}]{% if title and title != number %}{{ title }}{% endif %}",
        file_info,
        result,
        NameRenderOptions(target=NamingTarget.NFO_TITLE),
    )
    folder_rendered = render_name(
        "{{ letters }}/{{ number }}", file_info, result, NameRenderOptions(target=NamingTarget.FOLDER)
    )

    assert file_rendered.text == "EvilAngel.26.11.09.ChloeAmourDpThreesome"
    assert folder_rendered.text == "ABC/EvilAngel.26.11.09.ChloeAmourDpThreesome"
    assert title_rendered.text == "[EvilAngel.26.11.09]Chloe Amour DP Threesome"


def test_nfo_title_uses_original_number_when_no_base_number():
    """非欧美结果没有 base_number 时标题模板仍使用原番号."""
    file_info = _build_file_info()
    result = _build_result()

    title_rendered = render_name(
        "[{{ number }}]{{ title }}",
        file_info,
        result,
        NameRenderOptions(target=NamingTarget.NFO_TITLE),
    )

    assert title_rendered.text == "[ABC-123]中文标题"


def test_plain_legacy_text_is_not_interpreted_as_fields(monkeypatch):
    file_info = _build_file_info()
    result = _build_result()
    file_info.c_word = "-中字"

    monkeypatch.setattr(manager.config, "suffix_sort", [])
    rendered = render_name(
        "numbercnword originaltitle",
        file_info,
        result,
        NameRenderOptions(target=NamingTarget.FILE),
    )

    assert rendered.text == "numbercnword originaltitle"


def test_folder_template_keeps_template_separator_and_escapes_field_separator(monkeypatch):
    file_info = _build_file_info()
    result = _build_result()
    result.title = "A/B"

    monkeypatch.setattr(manager.config, "folder_name", "{{ letters }}/{{ title }}")
    monkeypatch.setattr(manager.config, "folder_name_max", 60)
    monkeypatch.setattr(manager.config, "folder_moword", False)
    monkeypatch.setattr(manager.config, "folder_hd", False)
    monkeypatch.setattr(manager.config, "folder_cnword", False)
    monkeypatch.setattr(manager.config, "success_file_move", True)
    monkeypatch.setattr(manager.config, "main_mode", 1)
    monkeypatch.setattr(manager.config, "soft_link", 0)

    _, folder_name = _get_folder_path(Path("D:/Media/Output"), file_info, result)

    assert folder_name == "ABC/A-B"


def test_folder_segment_keeps_user_written_hyphen_edges():
    file_info = _build_file_info()
    result = _build_result()

    rendered = render_name(
        "{{ letters }}/-{{ number }}-",
        file_info,
        result,
        NameRenderOptions(target=NamingTarget.FOLDER),
    )

    assert rendered.text == "ABC/-ABC-123"


def test_long_originaltitle_is_truncated_but_number_is_kept(monkeypatch):
    file_info = _build_file_info()
    result = _build_result()
    result.originaltitle = "很长的原标题" * 20

    monkeypatch.setattr(manager.config, "folder_name", "{{ number }} {{ originaltitle }}")
    monkeypatch.setattr(manager.config, "folder_name_max", 32)
    monkeypatch.setattr(manager.config, "folder_moword", False)
    monkeypatch.setattr(manager.config, "folder_hd", False)
    monkeypatch.setattr(manager.config, "folder_cnword", False)
    monkeypatch.setattr(manager.config, "success_file_move", True)
    monkeypatch.setattr(manager.config, "main_mode", 1)
    monkeypatch.setattr(manager.config, "soft_link", 0)

    _, folder_name = _get_folder_path(Path("D:/Media/Output"), file_info, result)

    assert folder_name.startswith("ABC-123 ")
    assert len(folder_name) <= 32
    assert "..." not in folder_name


def test_truncated_folder_segment_does_not_end_with_dot_or_ellipsis(monkeypatch):
    file_info = _build_file_info()
    result = _build_result()
    result.title = "浜崎真緒, 望月彩花, 黒川紗里奈, 今井ほのか"

    monkeypatch.setattr(manager.config, "folder_name", "{{ title }}/{{ number }}")
    monkeypatch.setattr(manager.config, "folder_name_max", 28)
    monkeypatch.setattr(manager.config, "folder_moword", False)
    monkeypatch.setattr(manager.config, "folder_hd", False)
    monkeypatch.setattr(manager.config, "folder_cnword", False)
    monkeypatch.setattr(manager.config, "success_file_move", True)
    monkeypatch.setattr(manager.config, "main_mode", 1)
    monkeypatch.setattr(manager.config, "soft_link", 0)

    _, folder_name = _get_folder_path(Path("D:/Media/Output"), file_info, result)

    assert folder_name.endswith("/ABC-123")
    assert "..." not in folder_name
    assert all(part and not part.endswith((".", " ")) for part in folder_name.split("/"))


def test_actor_truncation_keeps_complete_actor_names(monkeypatch):
    file_info = _build_file_info()
    result = _build_result()
    result.actor = "浜崎真緒,望月彩花,黒川紗里奈,今井ほのか"

    monkeypatch.setattr(manager.config, "folder_name", "{{ actor }}/{{ number }}")
    monkeypatch.setattr(manager.config, "folder_name_max", 16)
    monkeypatch.setattr(manager.config, "actor_name_max", 10)
    monkeypatch.setattr(manager.config, "folder_moword", False)
    monkeypatch.setattr(manager.config, "folder_hd", False)
    monkeypatch.setattr(manager.config, "folder_cnword", False)
    monkeypatch.setattr(manager.config, "success_file_move", True)
    monkeypatch.setattr(manager.config, "main_mode", 1)
    monkeypatch.setattr(manager.config, "soft_link", 0)

    _, folder_name = _get_folder_path(Path("D:/Media/Output"), file_info, result)

    assert folder_name == "浜崎真緒,望月彩花,黒川紗里奈/ABC-123"


def test_actor_truncation_drops_field_when_first_actor_does_not_fit(monkeypatch):
    file_info = _build_file_info()
    result = _build_result()
    result.actor = "VeryLongActorName,SecondActor"

    monkeypatch.setattr(manager.config, "folder_name", "{{ actor }}/{{ number }}")
    monkeypatch.setattr(manager.config, "folder_name_max", 10)
    monkeypatch.setattr(manager.config, "actor_name_max", 10)
    monkeypatch.setattr(manager.config, "folder_moword", False)
    monkeypatch.setattr(manager.config, "folder_hd", False)
    monkeypatch.setattr(manager.config, "folder_cnword", False)
    monkeypatch.setattr(manager.config, "success_file_move", True)
    monkeypatch.setattr(manager.config, "main_mode", 1)
    monkeypatch.setattr(manager.config, "soft_link", 0)

    _, folder_name = _get_folder_path(Path("D:/Media/Output"), file_info, result)

    assert folder_name == "ABC-123"


def test_folder_segments_avoid_windows_reserved_names(monkeypatch):
    file_info = _build_file_info()
    result = _build_result()
    result.actor = "CON"
    result.title = "COM1.txt"

    monkeypatch.setattr(manager.config, "folder_name", "{{ actor }}/{{ title }}")
    monkeypatch.setattr(manager.config, "folder_name_max", 60)
    monkeypatch.setattr(manager.config, "folder_moword", False)
    monkeypatch.setattr(manager.config, "folder_hd", False)
    monkeypatch.setattr(manager.config, "folder_cnword", False)
    monkeypatch.setattr(manager.config, "success_file_move", True)
    monkeypatch.setattr(manager.config, "main_mode", 1)
    monkeypatch.setattr(manager.config, "soft_link", 0)

    _, folder_name = _get_folder_path(Path("D:/Media/Output"), file_info, result)

    assert folder_name == "CON_/COM1_.txt"


def test_folder_max_length_is_applied_to_each_folder_segment():
    file_info = _build_file_info()
    result = _build_result()
    result.actor = "Actor"
    result.title = "Title"

    rendered = render_name(
        "abcdef./Title",
        file_info,
        result,
        NameRenderOptions(target=NamingTarget.FOLDER, max_length=7),
    )

    assert rendered.text == "abcdef/Title"
    assert all(len(part) <= 7 for part in rendered.text.split("/"))
    assert all(part and not part.endswith((".", " ")) for part in rendered.text.split("/"))


def test_repeated_actor_field_in_nested_folder_is_truncated_per_segment(monkeypatch):
    file_info = _build_file_info()
    result = _build_result()
    result.number = "DV-1234"
    result.title = "人格崩壊寸前までメスイキさせる追撃男潮噴射アクメ連発の超長いタイトル説明文テスト" * 2
    result.actor = "春野ゆこ,大槻ひびき,宮沢ちはる"

    monkeypatch.setattr(
        manager.config,
        "folder_name",
        "{{ actor }}/{{ number }}-{{ title }}-{{ actor }}-{{ release }}",
    )
    monkeypatch.setattr(manager.config, "folder_name_max", 20)
    monkeypatch.setattr(manager.config, "actor_name_max", 10)
    monkeypatch.setattr(manager.config, "folder_moword", False)
    monkeypatch.setattr(manager.config, "folder_hd", False)
    monkeypatch.setattr(manager.config, "folder_cnword", False)
    monkeypatch.setattr(manager.config, "success_file_move", True)
    monkeypatch.setattr(manager.config, "main_mode", 1)
    monkeypatch.setattr(manager.config, "soft_link", 0)

    _, folder_name = _get_folder_path(Path("D:/Media/Output"), file_info, result)

    actor_folder, movie_folder = folder_name.split("/")
    assert actor_folder == "春野ゆこ,大槻ひびき,宮沢ちはる"
    assert movie_folder == "DV-1234-2024-01-02"
    assert all(len(part) <= 20 for part in folder_name.split("/"))


def test_folder_template_keeps_cross_segment_jinja_block_compatible():
    file_info = _build_file_info()
    result = _build_result()
    result.actor = "演员A"

    rendered = render_name(
        "{% if actor %}{{ actor }}/{% endif %}{{ number }}",
        file_info,
        result,
        NameRenderOptions(target=NamingTarget.FOLDER, max_length=60),
    )

    assert rendered.text == "演员A/ABC-123"


def test_folder_template_splits_after_closed_jinja_block():
    file_info = _build_file_info()
    result = _build_result()
    result.actor = "演员A"

    rendered = render_name(
        "{% if actor %}{{ actor }}{% endif %}/{{ number }}",
        file_info,
        result,
        NameRenderOptions(target=NamingTarget.FOLDER, max_length=60),
    )

    assert rendered.text == "演员A/ABC-123"


def test_generate_file_name_uses_new_template(monkeypatch):
    file_info = _build_file_info()
    result = _build_result()
    result.studio = ""

    monkeypatch.setattr(
        manager.config,
        "naming_file",
        "{{ number }}{% if studio %} [{{ studio }}]{% endif %} {{ definition }}",
    )
    monkeypatch.setattr(manager.config, "file_name_max", 60)
    monkeypatch.setattr(manager.config, "file_moword", False)
    monkeypatch.setattr(manager.config, "file_hd", False)
    monkeypatch.setattr(manager.config, "file_cnword", False)
    monkeypatch.setattr(manager.config, "prevent_char", "")
    monkeypatch.setattr(manager.config, "success_file_rename", True)
    monkeypatch.setattr(manager.config, "main_mode", 1)

    assert _generate_file_name("", file_info, result) == "ABC-123 1080P"
