"""L5: the registered rate_limit download option accepts only yt-dlp rate values."""
import pytest

from app.registries.download_options import apply_download_options_argv, normalize_registered_options


@pytest.mark.parametrize("value", ["5M", "500K", "1.5G", "2000", " 3m "])
def test_rate_limit_accepts_plain_rates(value):
    assert normalize_registered_options({"rate_limit": value})["rate_limit"] == value.strip()


@pytest.mark.parametrize("value", ["5M --exec id", "--exec", "5MB", "abc", "5M;id", "-5M"])
def test_rate_limit_rejects_anything_else(value):
    with pytest.raises(ValueError):
        normalize_registered_options({"rate_limit": value})


def test_rate_limit_empty_means_unset_and_valid_value_becomes_one_argument():
    assert normalize_registered_options({"rate_limit": ""})["rate_limit"] is None
    assert normalize_registered_options({})["rate_limit"] is None
    argv = apply_download_options_argv(normalize_registered_options({"rate_limit": "5M"}))
    assert argv[argv.index("--limit-rate") + 1] == "5M"
