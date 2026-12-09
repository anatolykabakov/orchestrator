"""bag_by_build: беги по сборке — версия наката, коммит, MR adcu / сабмодуля / пакета, задача."""

from __future__ import annotations

import pytest

from orchestrator.core.services.bags import by_build

ADCU = by_build.ADCU
ADDON = "adas/mw/adcu/ft_project_atom_addon"
NAV = "adas/software/navigation"

# история adcu: M1 ← M2 (master); M1 ← R1 ← R2 (test/2026.49.4)
M1, M2, R1, R2 = ("a" * 39 + "1", "a" * 39 + "2", "b" * 39 + "1", "b" * 39 + "2")
PARENTS = {M2: M1, R1: M1, R2: R1}
FOREIGN = "f" * 40  # сборка не из adcu_soc_sw: коммита нет в репе
ADDON_PARENTS = {"a2": "a1", "a1": "a0"}


def _anc(parents, a, b):
    while b:
        if a == b:
            return True
        b = parents.get(b)
    return False


class Cli:
    def json(self, method, path):
        if "/repository/commits/" in path:
            short = path.rsplit("/", 1)[-1]
            return {"id": next(c for c in (M1, M2, R1, R2) if c.startswith(short))}
        if "/repository/files/" in path:
            ref = path.rsplit("ref=", 1)[-1]
            return {"blob_id": {R2: "a2", M2: "a0"}.get(ref, "")}
        raise AssertionError(path)


class Gl:
    cli = Cli()

    def _enc(self, p):
        return p.replace("/", "%2F")

    def branch_sha(self, proj, branch):
        return {"master": M2, "test/2026.49.4": R2}.get(branch, "")

    def is_ancestor(self, proj, a, b):
        if b == FOREIGN:
            raise RuntimeError("HTTP Error 400: Bad Request")
        return _anc(PARENTS if proj == ADCU else ADDON_PARENTS, a, b)

    def submodules(self, proj, ref):
        return [{"path": "depend/atom_addon", "project": ADDON, "sha": "a2", "branch": ""}]

    def mr_state(self, proj, iid):
        return {ADDON: {"sha": "a1"}, ADCU: {"sha": R1}, NAV: {"sha": "n1"}}[proj]

    def mrs_for_ticket(self, key, state="opened"):
        return [{"id": f"{NAV}!77"}, {"id": f"{ADDON}!346"}] if key == "ADAS-1" else []

    def raw_file(self, proj, path, ref):
        return '"navigation/0.16.2@atom/mr-77"' if ref == M2 and path.endswith("conan.lock") else ""


ROWS = [
    {"bag_name": "BAG_R", "vehicle": "pt-1", "adas_root_commit": R2, "duration": 1200},
    {"bag_name": "BAG_M", "vehicle": "pt-1", "adas_root_commit": M2, "duration": 600},
    {"bag_name": "BAG_M1", "vehicle": "pt-2", "adas_root_commit": M1, "duration": 600},
    {"bag_name": "BAG_X", "vehicle": "pt-2", "adas_root_commit": "", "duration": 600},
    {"bag_name": "BAG_F", "vehicle": "vc-1", "adas_root_commit": FOREIGN, "duration": 600},
]


def _bags(what):
    out = by_build.find(Gl(), what, ROWS)
    return [line.split()[0] for line in out.splitlines()[1:]]


def test_ride_version_is_build_of_ride_branch_not_master():
    # M1 есть и в ветке наката, но он из master — не сборка наката
    assert _bags("2026.49.4") == ["BAG_R"]
    assert _bags("test/2026.49.4") == ["BAG_R"]


def test_commit_short_sha_and_descendants():
    assert _bags(M1) == ["BAG_R", "BAG_M", "BAG_M1"]
    assert _bags(R1[:9]) == ["BAG_R"]  # короткий sha R1: только сборки с ним


def test_mr_adcu_submodule_and_package_pin():
    assert _bags(f"{ADCU}!5") == ["BAG_R"]
    assert _bags("adcu_soc_sw!5") == ["BAG_R"]
    assert _bags("ft_project_atom_addon!346") == ["BAG_R"]  # имя сабмодуля → проект; a1 в a2
    assert _bags(f"{NAV}!77") == ["BAG_M"]  # пин сборки MR в conan.lock


def test_ticket_any_of_its_mrs():
    out = by_build.find(Gl(), "ADAS-1", ROWS)
    assert "BAG_R" in out and "ft_project_atom_addon!346 в depend/atom_addon" in out
    assert "BAG_M " in out and "navigation!77 запинена" in out
    with pytest.raises(ValueError, match="нет MR"):
        by_build.find(Gl(), "ADAS-2", ROWS)


def test_unknown_project_short_name():
    with pytest.raises(ValueError, match="полный путь"):
        by_build.find(Gl(), "lmb!1", ROWS)


def test_foreign_build_is_skipped_not_fatal():
    out = by_build.find(Gl(), f"{ADCU}!5", ROWS)
    assert "не из adcu_soc_sw (пропущены): 1" in out.splitlines()[0]
