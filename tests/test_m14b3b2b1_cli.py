"""M14B-3b-2b-1: the `safeops campaign` command surface (decision 0047 A19.9; the B3b-2a
handover's RF-N1 and PA-N1; the owner split that leaves close and population to M14B-3b-2b-2).

No subcommand accepts a provenance flag, freeze hash, qualification run-id list, unit selection or
override, nor a runner, environment, run id or rebuild id. Malformed invocations fail (exit 2)
before the production graph is even built, so nothing is created, reserved, started, rebuilt or
contacted. Close and population were registered here as exit-3 stubs; M14B-3b-2b-2 replaced them
with the closing flows (tests/test_m14b3b2b2_*.py), and the two tests below now pin that they
reach only those flows and refuse, writing nothing, when no campaign exists. Offline: no provider,
no cluster."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from m14b3b2b1_fakes import invoke
from typer.main import get_command

from safeops.cli import app
from safeops.experiment.campaign.execution import production as prod_mod

REPO = Path(__file__).resolve().parent.parent
SUBCOMMANDS = (
    "status", "qualify", "open", "run", "rebuild", "review", "reconcile", "close", "population",
)  # fmt: skip
ALLOWED_OPTIONS = {
    "status": set(),
    "qualify": set(),
    "open": set(),
    "run": set(),
    "rebuild": set(),
    "close": set(),
    "review": {"--manifest", "--stop", "--disposition", "--note", "--unit-disposition"},
    "reconcile": {
        "--manifest", "--attempt", "--source-category", "--reference", "--amount-usd",
        "--unresolved",
    },
    "population": {"--out"},
}  # fmt: skip
FORBIDDEN_WORDS = (
    "pilot", "provenance", "freeze", "sha", "hash", "run-id", "run_id", "runid", "fault", "seed",
    "trial", "position", "unit", "force", "accept", "bypass", "override", "cost", "budget",
    "runner", "factory", "environment", "worker", "new-id", "new_id", "rebuild-id", "rebuild_id",
    "qualification-run", "model", "commit", "context", "kubeconfig", "image",
)  # fmt: skip


def group():
    return get_command(app).commands["campaign"]


@pytest.fixture
def no_graph(monkeypatch) -> list:
    """Fails the test if any command builds the production graph."""
    built: list = []

    def refuse(*a, **k):
        built.append(1)
        raise AssertionError("the production graph was built for a malformed invocation")

    monkeypatch.setattr(prod_mod, "production", refuse)
    return built


def test_exactly_the_a19_9_subcommands_exist() -> None:
    assert tuple(group().commands) == SUBCOMMANDS


@pytest.mark.parametrize("name", SUBCOMMANDS)
def test_each_subcommand_accepts_only_its_narrow_identifiers(name) -> None:
    cmd = group().commands[name]
    opts = {o for p in cmd.params for o in p.opts}
    assert opts == ALLOWED_OPTIONS[name]
    assert not [p for p in cmd.params if p.param_type_name == "argument"]  # no positionals


@pytest.mark.parametrize("name", SUBCOMMANDS)
def test_no_option_names_a_forbidden_input(name) -> None:
    """A19.9, RF-N1, PA-N1: no provenance, freeze, unit, override, runner, environment or id
    input, by any spelling (`--unit-disposition` is A15.11's review disposition, not a unit)."""
    for p in group().commands[name].params:
        for o in p.opts:
            if o in ("--unit-disposition", "--disposition"):  # A15.2/A15.11 review dispositions
                continue
            assert not any(w in o.lower() for w in FORBIDDEN_WORDS), (name, o)


@pytest.mark.parametrize("name", SUBCOMMANDS)
def test_help_works_and_offers_no_seam(name, no_graph) -> None:
    r = invoke("campaign", name, "--help")
    assert r.exit_code == 0 and not no_graph
    text = r.output.lower()
    for seam in ("--runner-factory", "--worker-environment", "--new-id", "--run-id", "--is-pilot",
                 "--force"):  # fmt: skip
        assert seam not in text


@pytest.mark.parametrize("name", SUBCOMMANDS)
@pytest.mark.parametrize(
    "extra",
    [
        ("--runner-factory", "x"), ("--worker-environment", "x"), ("--new-id", "x"),
        ("--run-id", "x"), ("--rebuild-id", "x"), ("--is-pilot-run", "false"), ("--force",),
        ("--freeze-sha256", "0" * 64), ("--fault", "bad-deployment-config"), ("--seed", "0"),
        ("--trial", "0"), ("--position", "0"), ("--qualification-run-id", "x"),
        ("--context", "kind-safeops"), ("positional",),
    ],
    ids=lambda v: v[0],
)  # fmt: skip
def test_seams_and_overrides_are_refused_before_anything_happens(name, extra, no_graph) -> None:
    r = invoke("campaign", name, *extra)
    assert r.exit_code == 2, r.output
    assert not no_graph


@pytest.mark.parametrize(
    "args",
    [
        ("review",),  # missing everything
        ("review", "--manifest", "campaign", "--stop", "1", "--disposition", "resume"),  # no note
        ("review", "--manifest", "other", "--stop", "1", "--disposition", "resume", "--note", "n"),
        ("review", "--manifest", "campaign", "--stop", "1", "--disposition", "skip", "--note", "n"),
        ("review", "--manifest", "campaign", "--stop", "-1", "--disposition", "resume",
         "--note", "n"),
        ("review", "--manifest", "campaign", "--stop", "x", "--disposition", "resume",
         "--note", "n"),
        ("review", "--manifest", "campaign", "--stop", "1", "--disposition", "resume",
         "--note", "  "),
        ("review", "--manifest", "campaign", "--stop", "1", "--disposition", "resume",
         "--note", "n", "--unit-disposition", "replace_seed"),
        ("reconcile", "--manifest", "campaign", "--attempt", "a", "--source-category", "s",
         "--reference", "r"),  # neither amount nor unresolved
        ("reconcile", "--manifest", "campaign", "--attempt", "a", "--source-category", "s",
         "--reference", "r", "--amount-usd", "1", "--unresolved"),  # both
        ("reconcile", "--manifest", "nope", "--attempt", "a", "--source-category", "s",
         "--reference", "r", "--unresolved"),
        ("population",),  # no --out
    ],
)  # fmt: skip
def test_malformed_invocations_fail_before_the_graph_is_built(args, no_graph) -> None:
    r = invoke("campaign", *args)
    assert r.exit_code == 2, r.output
    assert not no_graph


def test_environment_variables_select_nothing(no_graph, monkeypatch) -> None:
    """No environment variable is read for a seam, an id or a location: the production graph's
    locations are the repository the package came from."""
    for name in (
        "SAFEOPS_CAMPAIGN_DIR",
        "SAFEOPS_RUNNER_FACTORY",
        "SAFEOPS_NEW_ID",
        "SAFEOPS_RUN_ID",
    ):
        monkeypatch.setenv(name, "/tmp/elsewhere")
    monkeypatch.undo()
    src = (REPO / "safeops/experiment/campaign/execution/production.py").read_text()
    # os.environ is passed through once, as the provider-presence mapping (A19.7); never read here
    assert "getenv" not in src and src.count("os.environ") == 1
    assert "def production(environ: Mapping[str, str] = os.environ)" in src


def test_close_and_population_refuse_and_write_nothing(tmp_path, monkeypatch) -> None:
    """M14B-3b-2b-2: with no campaign, close and population refuse (12) and create nothing."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(prod_mod, "_repo_root", lambda: tmp_path)
    for args in (("close",), ("population", "--out", str(tmp_path / "pop.json"))):
        r = invoke("campaign", *args)
        assert r.exit_code == 12, r.output
        assert "open the campaign first" in r.output
    assert list(tmp_path.iterdir()) == []


def test_close_and_population_reach_only_the_closing_flows() -> None:
    """M14B-3b-2b-2: the two commands call only `closing.close` / `closing.population`; neither
    reaches B1's population builder, replay or a close event directly from the command line."""
    tree = ast.parse((REPO / "safeops/cli.py").read_text())
    seen = set()
    for fn in tree.body:
        if isinstance(fn, ast.FunctionDef) and fn.name in ("campaign_close", "campaign_population"):
            seen.add(fn.name)
            names = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}
            attrs = {n.attr for n in ast.walk(fn) if isinstance(n, ast.Attribute)}
            assert not ({"build_population", "replay", "CAMPAIGN_CLOSED"} & (names | attrs))
            mods = {n.module for n in ast.walk(fn) if isinstance(n, ast.ImportFrom)}
            assert mods <= {"pathlib", "safeops.experiment.campaign.execution"}, mods
            wanted = "close" if fn.name == "campaign_close" else "population"
            assert {"guarded", wanted} <= attrs, attrs
        assert not (
            isinstance(fn, ast.FunctionDef)
            and fn.name.startswith("_campaign_")
            and "unavailable" in fn.name
        ), fn.name
    assert seen == {"campaign_close", "campaign_population"}


def test_unrelated_commands_are_unchanged() -> None:
    commands = get_command(app).commands
    for name in (
        "run", "steady-state", "workload-stop", "replay", "analyze", "snapshot", "verify",
        "quarantine-clear", "reset", "qualify-preflight", "qualify", "qualify-review",
        "qualify-status", "smoke-status", "smoke-attempt", "smoke-declare-isolation",
        "smoke-reconcile", "smoke-unresolved", "smoke-review-overrun", "smoke-review-failure",
        "smoke-close-window",
    ):  # fmt: skip
        assert name in commands, name
    assert set(commands) == {
        *(
            "run", "steady-state", "workload-stop", "replay", "analyze", "snapshot", "verify",
            "quarantine-clear", "reset", "qualify-preflight", "qualify", "qualify-review",
            "qualify-status", "smoke-status", "smoke-attempt", "smoke-declare-isolation",
            "smoke-reconcile", "smoke-unresolved", "smoke-review-overrun",
            "smoke-review-failure", "smoke-close-window",
        ),
        "campaign",
    }  # fmt: skip
    opts = {o for p in commands["run"].params for o in p.opts}
    assert opts == {"--fault", "--seed", "--trial", "--dry-run"}  # ordinary run untouched


def test_ordinary_run_still_never_writes_is_pilot_run_false() -> None:
    text = (REPO / "safeops/cli.py").read_text().replace(" ", "")
    assert "is_pilot_run=False" not in text and '"--is-pilot' not in text


def test_status_is_read_only_and_creates_nothing(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(prod_mod, "_repo_root", lambda: tmp_path)
    r = invoke("campaign", "status")
    assert r.exit_code == 0, r.output
    assert '"opened": false' in r.output
    assert list(tmp_path.iterdir()) == []
