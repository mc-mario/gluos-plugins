"""PST.13: Steam's settings page says whether it is connected, and as whom, or which setting is
wrong. The repo's real plugin, database and runtime, asked as the server asks it
(``check.run``). Only the outbound HTTP call is faked: the small Steam world of
``test_steam_ppl6`` (``urllib.request.urlopen``); no test opens a socket. Steam's address is fixed,
so there is no address setting to blame: Steam not answering is never a setting's fault."""

# ruff: noqa: F401, F811 (the fixtures imported from the PPL.6 tests are then asked for by name)

import json
import sqlite3
import urllib.error
from typing import Any

import pytest

from glueos import validation
from glueos.plugins import check, registry
from glueos.policy import Policy
from tests.test_steam_ppl6 import (
    FORBIDDEN,
    ID,
    KEY,
    ME,
    PLUGINS,
    SUMMARIES,
    VANITY,
    Refused,
    World,
    installed,
    steam,
)


def checked(conn: sqlite3.Connection, **typed: Any) -> check.Check:
    plugin = registry.get_plugin(conn, ID)
    assert plugin is not None
    config = {k: v for k, v in {**(plugin.config or {}), **typed}.items() if v is not None}
    return check.run(conn, plugin, config, plugins_dir=PLUGINS, policy=Policy())


def says(found: check.Check) -> tuple[bool, str]:
    (part,) = found.parts
    assert (part.id, part.title) == ("steam", "Steam")
    return part.ok, part.says


def problems(found: check.Check) -> dict[str | None, str]:
    return {p.key: p.message for p in found.problems}


def test_the_page_has_one_group_a_check_and_titles_without_instructions() -> None:
    m = json.loads((PLUGINS / ID / "plugin.json").read_text())
    assert m["version"] == "0.4.0" and m["requires"] == {"gluos": ">=1.10.0 <2.0.0"}
    assert {"type": "check"} in m["triggers"]
    assert m["config_page"] == {
        "groups": [{"id": "steam", "title": "Steam", "settings": ["api_key", "profile"]}]
    }
    props = m["config_schema"]["properties"]
    assert [props[k]["title"] for k in ("api_key", "profile")] == ["Steam Web API key", "Profile"]
    assert "https://steamcommunity.com/dev/apikey" in props["api_key"]["description"]
    assert validation.validate_manifest(m) == []


def test_connected_says_as_whom(installed: sqlite3.Connection, steam: World) -> None:
    found = checked(installed)
    assert found.ok and found.problems == []
    assert says(found) == (True, "Connected as Endirable")
    assert steam.paths() == [SUMMARIES]


def test_a_custom_name_is_resolved_first(installed: sqlite3.Connection, steam: World) -> None:
    found = checked(installed, profile="https://steamcommunity.com/id/endirable/")
    assert says(found) == (True, "Connected as Endirable")
    assert steam.paths() == [VANITY, SUMMARIES]
    assert steam.log[0][1]["vanityurl"] == "endirable"


def test_a_refused_key_is_a_problem_under_the_key(
    installed: sqlite3.Connection, steam: World
) -> None:
    steam.fail[SUMMARIES] = Refused(403, FORBIDDEN)
    found = checked(installed, api_key="f" * 32)
    assert says(found) == (False, "It doesn't take the key")
    assert list(problems(found)) == ["api_key"]
    assert "https://steamcommunity.com/dev/apikey" in problems(found)["api_key"]
    assert "f" * 32 not in found.model_dump_json()


def test_a_key_that_cannot_be_one_is_said_without_a_call(
    installed: sqlite3.Connection, steam: World
) -> None:
    found = checked(installed, api_key="not-a-steam-key")
    assert says(found) == (False, "The key isn't one") and list(problems(found)) == ["api_key"]
    assert steam.log == []


@pytest.mark.parametrize(("typed", "key"), [({"api_key": None}, "api_key"),
                                             ({"profile": None}, "profile")])  # fmt: skip
def test_a_missing_setting_is_a_problem_and_no_call_is_made(
    installed: sqlite3.Connection, steam: World, typed: dict[str, None], key: str
) -> None:
    found = checked(installed, **typed)
    assert not found.ok and list(problems(found)) == [key]
    assert steam.log == []


@pytest.mark.parametrize(
    ("profile", "said"),
    [
        ("nobody_here", "Steam knows no profile by that name"),
        ("76561198999999999", "Steam knows no profile with that SteamID64"),
        ("not a name!", "Steam knows no profile by that name"),
    ],
)
def test_a_profile_steam_does_not_know_is_a_problem_under_it(
    installed: sqlite3.Connection, steam: World, profile: str, said: str
) -> None:
    found = checked(installed, profile=profile)
    assert says(found) == (False, "Unknown profile")
    assert list(problems(found)) == ["profile"] and problems(found)["profile"].startswith(said)


def test_a_private_profile_is_a_problem_under_it(
    installed: sqlite3.Connection, steam: World
) -> None:
    steam.me["communityvisibilitystate"] = 1
    found = checked(installed)
    assert says(found) == (False, "Endirable: the profile is private")
    assert list(problems(found)) == ["profile"] and "Privacy Settings" in problems(found)["profile"]


@pytest.mark.parametrize(
    ("fails", "said"),
    [
        (urllib.error.URLError("unreachable"), "Steam isn't answering: try again in a while"),
        (Refused(503), "Steam isn't answering: try again in a while"),
        (Refused(429), "Steam isn't answering: try again in a while"),
        (Refused(400), "Steam answers with an error: try again in a while"),
    ],
)
def test_steam_down_or_failing_blames_no_setting(
    installed: sqlite3.Connection, steam: World, fails: BaseException, said: str
) -> None:
    steam.fail[SUMMARIES] = fails
    found = checked(installed)
    assert says(found) == (False, said)
    assert found.problems == [] and not found.ok


def test_the_check_keeps_nothing_and_never_says_the_key(
    installed: sqlite3.Connection, steam: World
) -> None:
    before = registry.get_plugin(installed, ID)
    found = checked(installed, profile="endirable")
    after = registry.get_plugin(installed, ID)
    assert before is not None and after is not None and after.config == before.config
    assert installed.execute("SELECT COUNT(*) FROM plugin_records").fetchone()[0] == 0
    assert KEY not in found.model_dump_json() and ME not in found.model_dump_json()
