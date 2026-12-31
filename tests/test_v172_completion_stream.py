"""Continuous completions must add cards without replacing the open Library."""
import os

from completion_stream import run_scenario


def test_library_receives_continuous_completions_without_reloading(tmp_path):
    duration = float(os.environ.get("KP_COMPLETION_TEST_SECONDS", "22"))
    result = run_scenario(tmp_path, duration=duration)
    assert result["errors"] == [], result
    assert result["list_requests"] == 1, result
    assert result["failed_list_requests"] == 0, result
    assert result["initial_replacements"] == 0, result
    assert result["sameInitial"], result
    assert result["empty_samples"] == 0, result
    assert result["completedVisible"] == result["completions"], result
    assert result["observed_initial_removals"] == 0, result
    assert result["cards"] == result["library_size"] + result["completions"], result
    assert result["loading_samples"] == 0, result
    assert not result["loading"], result
    assert result["busy"] in (None, "false"), result
    assert result["firstCardMs"] is not None, result
    assert result["download_requests"] <= 2, result
