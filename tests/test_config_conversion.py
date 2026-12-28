import json
from pathlib import Path

from mdcx.config.enums import (
    DownloadableFile,
    EmbyAction,
    FixedScrapingType,
    HDPicSource,
    KeepableFile,
    Switch,
    Website,
)
from mdcx.config.models import DEFAULT_FIELD_SITE_PRIORITY, Config
from mdcx.config.resource_policy import resource_policy
from mdcx.config.v1 import ConfigV1
from mdcx.controllers.main_window.site_priority_dialog import (
    FIELD_PRIORITY_FIELDS,
    _sync_field_sites_after_type_sites_changed,
)
from mdcx.gen.field_enums import CrawlerResultFields
from tests.random_generator import generate_random_pydantic_instance


def generate_random_config() -> Config:
    """生成具有随机字段值的 Config 实例"""
    r = generate_random_pydantic_instance(
        Config,
        no_default=True,
        allow_default=[
            "website_set",
            "headless_browser_sites",
        ],
    )
    d = r.model_dump(mode="json")

    errors = []

    def dict_fields_all_different(d1: dict, d2: dict) -> bool:
        """
        递归检查两个字典是否所有字段都不相同.

        Returns:
            bool: 如果所有字段都不相同返回 True，否则返回 False
        """
        for key in d1:
            if key not in d2:  # 非共同字段, 视为不同
                continue

            value1 = d1[key]
            value2 = d2[key]

            # 如果值相同,返回 False
            if value1 == value2:
                errors.append(f"字段 '{key}' 的值相同: {value1}")
                return False

            # 如果都是字典,递归检查
            if isinstance(value1, dict) and isinstance(value2, dict):
                if not dict_fields_all_different(value1, value2):
                    return False

        return True

    # 检查任何字段都与默认值不相同
    # default = Config().model_dump(mode="json")
    # assert dict_fields_all_different(d, default), "生成的随机配置中存在与默认值相同的字段: " + ", ".join(errors)

    return Config.model_validate(d)


def test_config_default_keep_files_match_default_template():
    data = json.loads(Path("resources/config/default_config.json").read_text(encoding="utf-8"))
    Config.update(data)
    template_config = Config.model_validate(data)

    assert Config().keep_files == template_config.keep_files == [KeepableFile.TRAILER, KeepableFile.THEME_VIDEOS]


def test_resource_policy_exposes_download_and_keep_semantics():
    policy = resource_policy(
        DownloadableFile.POSTER,
        KeepableFile.POSTER,
        download_files=[DownloadableFile.POSTER],
        keep_files=[],
    )

    assert policy.should_download is True
    assert policy.should_keep is False
    assert policy.should_remove_existing is False

    remove_policy = resource_policy(
        DownloadableFile.POSTER,
        KeepableFile.POSTER,
        download_files=[],
        keep_files=[],
    )

    assert remove_policy.should_download is False
    assert remove_policy.should_keep is False
    assert remove_policy.should_remove_existing is True


def test_from_legacy():
    """测试从旧版配置转换为新版配置"""
    config_v1 = ConfigV1()
    config_v1.wuma_style = "test_value"
    config_v1.javdb_website = "https://test.com"  # type: ignore

    config = Config.from_legacy(config_v1.__dict__.copy())

    assert Website.JAVDB in config.site_configs
    assert config.get_site_url(Website.JAVDB) == "https://test.com"
    assert config.wuma_style == "test_value"
    assert config.folder_moword is True
    assert config.file_moword is True
    assert config.folder_hd is True
    assert config.file_hd is True


def test_config_update_removes_old_youma_poster_option_without_enabling_new_option():
    data = {"download_files": ["poster", "youma_use_poster"]}

    Config.update(data)
    config = Config.model_validate(data)

    assert DownloadableFile.POSTER_AUTO_BEST not in config.download_files
    assert "youma_use_poster" not in config.model_dump(mode="json")["download_files"]


def test_config_builds_type_field_priority_from_legacy_field_configs():
    data = {
        "website_youma": ["dmm", "javdb"],
        "field_configs": {
            "title": {
                "site_prority": ["javdb", "dmm", "javbus"],
                "language": "jp",
                "translate": True,
            }
        },
    }

    Config.update(data)
    config = Config.model_validate(data)

    assert config.website_youma == [Website.DMM, Website.JAVDB]
    assert config.get_type_field_config(FixedScrapingType.YOUMA, CrawlerResultFields.TITLE).site_prority == [
        Website.JAVDB,
        Website.DMM,
    ]


def test_config_default_site_priorities_follow_current_frontend_defaults():
    config = Config()

    assert config.website_youma == [
        Website.MGSTAGE,
        Website.OFFICIAL,
        Website.MISSAV,
        Website.JAVBUS,
        Website.JAVDBAPI,
        Website.JAV321,
        Website.DMM,
        Website.AVBASE,
        Website.JAVRATE,
        Website.AVFAN,
        Website.JAVARCHIVE,
        Website.LIBREDMM,
        Website.AVWIKIDB,
        Website.R18DEV,
    ]
    assert config.website_wuma == [
        Website.MISSAV,
        Website.CARIBBEANCOM,
        Website.CARIBBEANCOMPR,
        Website.HEYZO,
        Website.MMTV,
        Website.AVSOX,
        Website.JAVRATE,
        Website.JAVARCHIVE,
    ]
    assert config.website_suren == [
        Website.MGSTAGE,
        Website.JAVBUS,
        Website.JAV321,
        Website.DMM,
        Website.AVBASE,
        Website.MMTV,
        Website.AVWIKIDB,
    ]
    assert config.website_fc2 == [Website.FC2, Website.MMTV, Website.FC2HUB, Website.FC2CLUB, Website.JAVARCHIVE]
    assert config.website_oumei == [Website.THEPORNDB]
    assert config.website_guochan == [
        Website.CNMDB,
        Website.HDOUBAN,
        Website.MADOUQU,
        Website.JAVDAY,
        Website.MDTV,
    ]
    assert config.get_field_config(CrawlerResultFields.TITLE).site_prority == DEFAULT_FIELD_SITE_PRIORITY
    assert config.get_type_field_config(FixedScrapingType.YOUMA, CrawlerResultFields.TITLE).site_prority == [
        Website.DMM,
        Website.OFFICIAL,
        Website.MGSTAGE,
        Website.AVBASE,
        Website.JAV321,
        Website.JAVBUS,
        Website.MISSAV,
        Website.JAVRATE,
        Website.AVFAN,
        Website.JAVARCHIVE,
        Website.LIBREDMM,
        Website.AVWIKIDB,
        Website.R18DEV,
    ]
    assert config.get_type_field_config(FixedScrapingType.FC2, CrawlerResultFields.TITLE).site_prority == [
        Website.MMTV,
        Website.FC2HUB,
        Website.FC2,
        Website.JAVARCHIVE,
    ]


def test_removed_hd_pic_sources_are_filtered_from_old_config():
    data = {
        "download_hd_pics": [
            "poster",
            "thumb",
            "amazon",
            "official",
            "google",
            "goo_only",
        ],
        "google_used": ["m.media-amazon.com"],
        "google_exclude": ["fake"],
        "config_version": 1,
    }

    Config.update(data)
    config = Config.model_validate(data)

    assert config.download_hd_pics == [HDPicSource.AMAZON]
    assert config.config_version == 4
    assert "google_used" not in data
    assert "google_exclude" not in data


def test_old_config_gets_default_amazon_strict_pic_verify():
    data = {"config_version": 1}

    Config.update(data)
    config = Config.model_validate(data)

    assert config.amazon_skip_poster_size_precheck is False
    assert config.amazon_strict_pic_verify is False
    assert config.field_priority_try_all_images is False


def test_old_config_gets_default_amazon_jubei_search():
    """jubei 辅助搜索默认关闭：旧配置缺少该字段时按 False 加载。"""
    data = {"config_version": 1}

    Config.update(data)
    config = Config.model_validate(data)

    assert config.amazon_jubei_search is False


def test_old_config_gets_default_skip_failed_files():
    """#126: 旧配置没有 skip_failed_files 时按默认值开启加载。"""
    data = {"config_version": 1}

    Config.update(data)
    config = Config.model_validate(data)

    assert config.skip_failed_files is True


def test_old_config_gets_default_avfan_cookie():
    """avfan 新增 cookie 字段后, 旧配置没有该字段时按空字符串加载, 不影响已有配置。"""
    data = {"config_version": 1}

    Config.update(data)
    config = Config.model_validate(data)

    assert config.avfan == ""


def test_skip_failed_files_can_be_disabled():
    data = Config().model_dump(mode="json")
    data["skip_failed_files"] = False

    Config.update(data)
    config = Config.model_validate(data)

    assert config.skip_failed_files is False


def test_frontend_field_priority_fields_include_legacy_configurable_fields():
    assert CrawlerResultFields.ORIGINALTITLE in FIELD_PRIORITY_FIELDS
    assert CrawlerResultFields.ORIGINALPLOT in FIELD_PRIORITY_FIELDS
    assert CrawlerResultFields.ALL_ACTORS in FIELD_PRIORITY_FIELDS


def test_sync_field_sites_after_type_sites_changed_preserves_field_order():
    assert _sync_field_sites_after_type_sites_changed(
        [Website.JAVDB, Website.DMM],
        [Website.DMM, Website.JAVDB, Website.JAVBUS],
        [Website.JAVBUS, Website.JAVDB, Website.MGSTAGE, Website.DMM],
    ) == [Website.JAVDB, Website.DMM, Website.MGSTAGE]


def test_default_config_template_is_valid_json_and_matches_current_model():
    template_path = Path("resources/config/default_config.json")
    template = json.loads(template_path.read_text(encoding="utf-8"))

    config = Config.model_validate(template)

    assert config.media_path == "D:\\Media\\Input"
    assert config.softlink_path == "X:\\Media\\Softlink"
    assert config.failed_output_folder == "D:\\Media\\Input\\failed"
    assert config.amazon_skip_poster_size_precheck is False
    assert config.amazon_strict_pic_verify is False
    assert config.amazon_jubei_search is False
    assert config.field_priority_try_all_images is False
    assert config.website_youma == Config().website_youma
    assert config.get_field_config(CrawlerResultFields.TITLE).site_prority == DEFAULT_FIELD_SITE_PRIORITY
    for field in CrawlerResultFields:
        assert config.get_field_config(field) == Config().get_field_config(field)


def test_builtin_naming_templates_are_migrated_to_jinja2_syntax():
    data = {
        "folder_name": "letters/number",
        "naming_file": "number",
        "naming_media": "[number]title",
        "update_a_folder": "actor",
        "update_b_folder": "number actor",
        "update_c_filetemplate": "number",
        "update_d_folder": "number actor",
        "update_titletemplate": "number title",
    }

    Config.update(data)

    assert data["folder_name"] == "{{ letters }}/{{ number }}"
    assert data["naming_file"] == "{{ number }}"
    assert data["naming_media"] == "[{{ number }}]{% if title and title != number %}{{ title }}{% endif %}"
    assert data["update_a_folder"] == "{{ actor }}"
    assert data["update_b_folder"] == "{{ number }} {{ actor }}"
    assert data["update_c_filetemplate"] == "{{ number }}"
    assert data["update_d_folder"] == "{{ number }} {{ actor }}"
    assert data["update_titletemplate"] == "{{ number }} {{ title }}"
    Config.model_validate(data)


def test_braced_naming_templates_are_migrated_to_jinja2_syntax():
    data = {
        "naming_file": "{number}{?studio: [{studio}]} {definition}",
    }

    Config.update(data)

    assert data["naming_file"] == "{{ number }}{% if studio %} [{{ studio }}]{% endif %} {{ definition }}"
    Config.model_validate(data)


def test_legacy_config_gets_ai_fix_switch_enabled():
    """v2 及更早的配置里没有 AI 优化开关, 迁移后应默认开启以保持原有行为。"""
    data = {"config_version": 2, "emby_on": ["actor_photo_net", "actor_photo_miss"]}

    Config.update(data)
    config = Config.model_validate(data)

    assert EmbyAction.ACTOR_PHOTO_AI_FIX in config.emby_on
    assert config.config_version == 4


def test_v3_config_keeps_ai_fix_disabled_by_user():
    """已经升到 v3 的配置里没有这个值, 说明是用户主动取消勾选, 不能每次加载又加回去。"""
    data = {"config_version": 3, "emby_on": ["actor_photo_net"]}

    Config.update(data)
    config = Config.model_validate(data)

    assert EmbyAction.ACTOR_PHOTO_AI_FIX not in config.emby_on


def test_v3_config_migrates_tmdb_key_with_empty_default():
    data = {"config_version": 3}

    Config.update(data)
    config = Config.model_validate(data)

    assert config.config_version == 4
    assert config.tmdb_api_key == ""


def test_tmdb_key_migration_trims_and_normalizes_invalid_values():
    data = {"config_version": 4, "tmdb_api_key": "  test-key  "}

    Config.update(data)
    config = Config.model_validate(data)
    assert config.tmdb_api_key == "test-key"

    invalid_data = {"config_version": 4, "tmdb_api_key": 123}
    Config.update(invalid_data)
    assert Config.model_validate(invalid_data).tmdb_api_key == ""


def test_dir_monitor_config_defaults_and_switch():
    """目录监控为附加配置: 旧配置缺少字段时取默认值, 开关默认关闭。"""
    assert Config().monitor_wait_seconds == 60
    assert Switch.DIR_MONITOR not in Config().switch_on
    assert Switch.DIR_MONITOR.value == "dir_monitor"
    assert Switch.DIR_MONITOR in Switch

    data = {"config_version": 4, "switch_on": ["dir_monitor"], "monitor_wait_seconds": 45}
    Config.update(data)
    config = Config.model_validate(data)
    assert Switch.DIR_MONITOR in config.switch_on
    assert config.monitor_wait_seconds == 45

    legacy = {"config_version": 4, "switch_on": ["remain_task"]}
    Config.update(legacy)
    legacy_config = Config.model_validate(legacy)
    assert legacy_config.monitor_wait_seconds == 60
    assert Switch.DIR_MONITOR not in legacy_config.switch_on
