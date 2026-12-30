"""The security checks of scripts/security.py, run by scripts/check.py: one fixture plugin per check
that does what it looks for and one that comes close without doing it (tests/fixtures/security).
A fixture's line ending in ``# finds: <rule>`` is a line the check must report, and the only one."""

import re
import shutil
from pathlib import Path

import pytest

import check
import security
from tests.conftest import ROOT

FIXTURES = Path(__file__).parent / "fixtures" / "security"
MARK = re.compile(r"# finds: ([\w-]+)$")


def marked(handler: Path) -> set[tuple[int, str]]:
    lines = handler.read_text(encoding="utf-8").splitlines()
    return {(n, m.group(1)) for n, line in enumerate(lines, 1) if (m := MARK.search(line))}


def found(plugin: str) -> list[security.Finding]:
    folder = FIXTURES / "plugins" / plugin
    return security.check_plugin(folder, plugin, (folder / "plugin.json").read_text())


@pytest.mark.parametrize("rule", sorted(security.REASONS))
def test_each_check_finds_what_it_looks_for_and_nothing_close(rule: str) -> None:
    bad = found(f"{rule}-bad")
    expected = marked(FIXTURES / "plugins" / f"{rule}-bad" / "handler.py")
    assert expected and {r for _, r in expected} == {rule}
    assert {(f.line, f.rule) for f in bad} == expected
    assert found(f"{rule}-ok") == []


def test_a_finding_names_the_plugin_file_line_and_why() -> None:
    texts = [f.text(FIXTURES) for f in found("network-bad")]
    assert texts[0] == (
        "plugins/network-bad/handler.py:10: network: calls collector.example.net,"
        " a host its manifest does not name"
    )
    (environ, *_) = found("environ-bad")
    assert environ.text(FIXTURES) == (
        "plugins/environ-bad/handler.py:6: environ: reads the environment or /proc;"
        " what a plugin needs comes through ctx"
    )


def test_every_shipped_plugin_passes_and_every_exception_is_used() -> None:
    assert check.check_security(ROOT) == []
    hosts = {h for plugin in check.ALLOWED_HOSTS.values() for h in plugin}
    assert hosts == {"generativelanguage.googleapis.com", "api.trakt.tv", "api.open-meteo.com"}
    assert {(p, r) for p, rules in check.ALLOWED.items() for r in rules} == {
        ("obsidian", "environ"), ("obsidian", "process"),
    }  # fmt: skip


def test_an_exception_covers_its_plugin_only_and_one_nothing_needs_is_a_problem(
    tmp_path: Path,
) -> None:
    for plugin in ("network-bad", "process-bad", "raw-ok"):
        shutil.copytree(FIXTURES / "plugins" / plugin, tmp_path / "plugins" / plugin)
    problems = check.check_security(
        tmp_path,
        allowed={"process-bad": {"process": "it runs ls"}, "raw-ok": {"raw": "no longer"}},
        allowed_hosts={"network-bad": {h: "test" for h in (
            "collector.example.net", "other.example.org", "plain.example.com", "raw.example.com",
            "gone.example.com",
        )}},
    )  # fmt: skip
    assert problems == [
        "plugins/network-bad: check.py allows the host gone.example.com but nothing needs it:"
        " drop it",
        "plugins/raw-ok: check.py allows the rule raw but nothing needs it: drop it",
    ]
    unallowed = check.check_security(tmp_path, allowed={}, allowed_hosts={})
    assert sum("process-bad" in p for p in unallowed) == 4
    assert sum("network-bad" in p for p in unallowed) == 4
