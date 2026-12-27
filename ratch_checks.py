"""Generic repository-invariant gates run by the CI ``ratch`` job.

The domain checks stay in ``tests/lint_*.py`` (stdlib-only, bare-venv safe).
This manifest opts into ratch's mechanical hygiene gates only; ratch is a
third-party CLI pinned in ci.yml, never imported by the lint tier. Modules
are loaded by name so a checkout without the dev-only ratch package still
leaves this manifest importable for static analysis.
"""
import importlib


def _load(module, name):
    return getattr(importlib.import_module("ratch.checks." + module), name)


GATE_ANCHOR = "42e237c9c6e7bc21dc9b12850cfb6feca79b51d0"


CHECKS = [
    _load("forbidden_literal", "NoForbiddenLiteral")(
        patterns=("cl[a]ude",),
        commit="history",
    ),
    _load("ai_signatures", "NoAiSignatures")(
        identity_allow=(r"actions@users\.noreply\.github\.com",),
        fail_stale=True,
    ),
    _load("first_person", "NoFirstPerson")(
        strip_code=True,
        docstrings=True,
        exclude_paths=("AGENTS.md", "radar-log*.md", "skills/**"),
    ),
    _load("loc_cap", "LocCap")(budgets={
        "tests/lint_public_surface.py": 1200,
        "tests/lint_workflows.py": 1300,
    }),
    _load("repo_root_ssot", "RepoRootSSot")(ssot="tests/support.py"),
    _load("circular_import", "NoCircularImport")(package="core"),
    _load("conflict_markers", "NoConflictMarkers")(),
    _load("vacuous_assert", "NoVacuousAssert")(),
    _load("hash_named_test", "NoHashNamedTest")(),
    _load("todo_issue", "TodoHasIssueRef")(),
    _load("reassurance", "NoReassuranceWords")(),
    _load("font_cdn", "NoExternalFontCdn")(),
    _load("autoclose", "NoAutocloseKeywords")(),
    _load("skipped_tests", "NoSkippedTests")(
        paths=("tests/test_*.py",),
        frameworks=("unittest",),
    ),
    _load("manifest_purity", "ManifestPurity")(),
    _load("exemption_liveness", "ExemptionLiveness")(check_scopes=True),
    _load("plugin_registry", "PluginRegistry")(configured=True),
    _load("gate_integrity", "GateIntegrity")(anchor=GATE_ANCHOR),
    _load("exemption_growth", "ExemptionGrowth")(anchor=GATE_ANCHOR),
]
