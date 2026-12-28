import os
import pwd
import re

import pytest

from steward import config, doctor

REPO = '[[repos]]\nname = "app"\nslug = "o/a"\n'
CHECK = '[[checks]]\nname = "api"\ngroup = "g"\ncommand = ["./api.sh"]\n'


@pytest.mark.parametrize(
    ("text", "names"),
    [
        ("timezone = ", ""),
        ("\xff\xfe", ""),
        ('timezone = "Mars/Olympus"', "timezone"),
        ('[dispatch]\nbackend = "tmux"', "dispatch.backend"),
        ('[dispatch]\nagent = "gpt"', "dispatch.agent"),
        ('[[repos]]\nname = "../escape"\nslug = "o/r"', "repos[0].name"),
        ('[[repos]]\nname = "app"', "repos[0].slug"),
        # Each becomes a path (src/<name>, rules/<name>.md), one file where case folds, as on macOS (#405)
        ('[[repos]]\nname = "app"\nslug = "o/a"\n[[repos]]\nname = "App"\nslug = "o/b"', "repos[1].name"),
        ('[rules]\nauthor = ["../../secrets"]', "rules.author"),
        ('[rules]\nauthor = ["style"]\ngate = ["Style"]', "rules.gate"),
        ('[rules]\nauthr = ["checks-in-services"]', "rules.authr"),
        ('[due]\ngate = "soon"', "due.gate"),
        ("[plain.allowed_tools]\ngate = [1]", "plain.allowed_tools.gate"),
        # Relative, it would name a tool in the caller's directory, which a lane chooses
        ('[secrets]\nsecret_tool = "bin/secret-tool"', "secrets.secret_tool"),
        ('[secrets]\nkeepassxc_cli = "bin/keepassxc-cli"', "secrets.keepassxc_cli"),
        # ssh would read it as an option
        ('[[machines]]\nname = "far"\nssh = "-oProxyCommand=id"\nroot = "/r"', "machines[0].ssh"),
        ('[[machines]]\nname = "far"\nssh = "far"\nroot = "r"', "machines[0].root"),
        # GitHub's name of the app, not its slug, would match no run
        (f'{REPO}checks = ["test"]\nchecks_app = "GitHub Actions"', "repos[0].checks_app"),
        # With no `checks` it would guard nothing
        (f'{REPO}checks_app = "github-actions"', "repos[0].checks_app"),
        (CHECK + CHECK, "checks[1].name"),
        (CHECK.replace('group = "g"', 'group = "../g"'), "checks[0].group"),
        # One lock and monitor file on a case-folding filesystem, as macOS's
        (CHECK + CHECK.replace('"api"', '"web"').replace('"g"', '"G"'), "checks[1].group"),
        (CHECK.replace('["./api.sh"]', '"./api.sh"'), "checks[0].command"),
        (CHECK.replace('["./api.sh"]', "[]"), "checks[0].command"),
        (CHECK + "interval = 0\n", "checks[0].interval"),
        (CHECK + 'timeout = "5s"\n', "checks[0].timeout"),
        ("[lanes]\nmax = 0", "lanes.max"),
        ('[lanes]\nmin_available_mb = "15G"', "lanes.min_available_mb"),
        ("[heavy]\nplaces = 0", "heavy.places"),
        ('[heavy]\ntime_limit = "soon"', "heavy.time_limit"),
        # A lane branch's prefix: lowercase words ending in /, never none (#738)
        ('[lanes]\nbranch_prefix = "fix"', "lanes.branch_prefix"),
        ('[lanes]\nbranch_prefix = ""', "lanes.branch_prefix"),
        # And room for a lane id in 100 characters
        (f'[lanes]\nbranch_prefix = "{"a" * 69}/"', "lanes.branch_prefix"),
    ],
    ids=[
        "not-toml",
        "not-utf-8",
        "timezone",
        "backend",
        "agent",
        "repo-name-path",
        "repo-without-slug",
        "repo-names-fold-alike",
        "rule-name-path",
        "rule-names-fold-alike",
        "unknown-lane-kind",
        "due",
        "args-type",
        "secret-tool-relative",
        "keepassxc-cli-relative",
        "machine-ssh-option",
        "machine-root-relative",
        "checks-app-name",
        "checks-app-without-checks",
        "check-name-twice",
        "check-group-path",
        "check-groups-fold-alike",
        "check-command-string",
        "check-command-empty",
        "check-interval-zero",
        "check-timeout-type",
        "lanes-max-zero",
        "lanes-floor-type",
        "heavy-places-zero",
        "heavy-time-limit",
        "lanes-branch-prefix-no-slash",
        "lanes-branch-prefix-empty",
        "lanes-branch-prefix-too-long",
    ],
)
def test_an_invalid_project_toml_names_the_bad_key(tmp_path, text, names):
    # Latin-1 leaves ASCII as is and makes `not-utf-8` invalid UTF-8 (a UTF-16 byte order mark).
    (tmp_path / "project.toml").write_text(text, encoding="latin-1")
    with pytest.raises(config.ConfigError, match=re.escape(f"project.toml: {names}")):
        config.load(tmp_path)


def test_one_rule_under_two_kinds_and_a_repo_named_like_a_rule_load(tmp_path):
    # One name under two kinds is one rules/<name>.md, and src/app is not rules/App.md (#405)
    (tmp_path / "project.toml").write_text(
        '[[repos]]\nname = "app"\nslug = "o/a"\n[rules]\nauthor = ["style", "App"]\ngate = ["style"]'
    )
    loaded = config.load(tmp_path)
    assert (loaded.rules["author"], loaded.rules["gate"]) == (("style", "App"), ("style",))


def test_a_secret_tool_under_home_is_each_machines_own_and_never_the_callers_home(tmp_path, monkeypatch):
    # One synced project.toml on two machines whose user names and homes differ (#568): `~/` is the home the
    # system lists for the user steward runs as there, never $HOME, which a lane sets as it sets PATH
    (tmp_path / "project.toml").write_text(
        '[secrets]\nsecret_tool = "~/bin/secret-tool"\nkeepassxc_cli = "~/bin/keepassxc-cli"\n'
    )
    monkeypatch.setenv("HOME", str(tmp_path / "a-lanes-home"))
    for user, home in [("a", "/home/a"), ("b", "/Users/b")]:
        entry = pwd.struct_passwd((user, "x", os.getuid(), os.getgid(), user, home, "/bin/sh"))
        monkeypatch.setattr(pwd, "getpwuid", lambda uid, entry=entry: entry)
        loaded = config.load(tmp_path)
        assert (loaded.secret_tool, loaded.keepassxc_cli) == (
            f"{home}/bin/secret-tool",
            f"{home}/bin/keepassxc-cli",
        )
    # A uid the system lists no home for (a container's bare uid) is steward's own config error, never a crash
    monkeypatch.setattr(pwd, "getpwuid", {}.__getitem__)  # KeyError, as pwd raises
    with pytest.raises(config.ConfigError, match=f"secret_tool.*names ~/, .*no home for uid {os.getuid()}"):
        config.load(tmp_path)


def test_unknown_keys_from_a_newer_steward_warn_without_failing_doctor(project, monkeypatch):
    monkeypatch.setenv("STEWARD_TMUX", "steward-test-no-tmux")  # host tmux fails tmux.server (#449)
    (project / "project.toml").write_text('ci_jobs = ["check"]\n[dispatch]\nlease = true\n')
    report = doctor.diagnose(str(project), dict(os.environ), project)
    # Only its sync fails: a root outside ~/Projects syncs to no other machine (test_doctor's rows)
    assert {check["name"] for check in report["checks"] if check["status"] == "FAIL"} == {"sync"}
    project_warnings = [check for check in report["checks"] if check["name"] == "project"]
    assert [check["detail"] for check in project_warnings if check["status"] == "WARN"] == [
        "project.toml: unknown key ci_jobs",
        "project.toml: unknown key dispatch.lease",
    ]


def test_a_check_takes_its_stated_defaults_and_an_unknown_key_of_it_warns(tmp_path):
    (tmp_path / "project.toml").write_text(CHECK + "retries = 3\n")
    loaded = config.load(tmp_path)
    assert loaded.checks == (config.Check("api", "g", ("./api.sh",), interval=60, timeout=30),)
    assert loaded.unknown_keys == ("checks[0].retries",)


@pytest.mark.parametrize(("text", "seconds"), [("90m", 5400), ("1h30m", 5400), ("1d", 86400), ("45s", 45)])
def test_due_durations(text, seconds):
    assert config.parse_duration(text) == seconds
