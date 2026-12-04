#!/usr/bin/env bash
# Корпус LMB — то же, что CI-джоба dataset_check (run_dataset.py по lmb_cases.json, гейты gates.json), после
# conan build в том же дереве. 27.11 lmb!195: verify гонял только ctest — корпус ломался после push (CI красный,
# автопочинка выключала флаг), а A/B против master модель сделать не могла («нет корпуса»).
# Плюс A/B против текущего origin/master: прогон master кэшируется по sha (один раз на sha master, отдельный
# worktree и сборка); --compare — в лог (информативно), статус — по гейтам, как в CI.
set -euo pipefail
if [ -n "${ORC_TEST_FILTER:-}" ]; then  # build_check по фильтру тестов — без корпуса (его прогонит гейт перед push)
  echo "dataset: прогон по фильтру тестов — корпус пропущен"
  exit 0
fi
cases=docs/testing/cases/registry/lmb_cases.json
gates=docs/testing/cases/gates/gates.json
tool=docs/neuroslope/tools/run_dataset.py
corpus_gz=docs/testing/cases/data/corpus.tar.gz
if [ ! -f "$cases" ] || [ ! -f "$gates" ] || [ ! -f "$tool" ] || [ ! -f "$corpus_gz" ]; then
  echo "dataset: в дереве нет корпуса/гейтов ($cases, $gates) — пропуск"
  exit 0
fi
cache="${ORC_CACHE:-$HOME/.cache/orc}"
mkdir -p "$cache/lmb-corpus" "$cache/lmb-dataset"

# корпус: LFS-указатель → докачать; распаковка один раз на версию архива
if head -c 200 "$corpus_gz" | grep -q "git-lfs.github.com/spec"; then
  git lfs pull -I "$corpus_gz"
fi
oid=$(sha256sum "$corpus_gz" | cut -c1-16)
corpus="$cache/lmb-corpus/$oid"
(
  flock 9
  if [ ! -f "$corpus/.ok" ]; then
    rm -rf "$corpus" && mkdir -p "$corpus"
    tar -xzf "$corpus_gz" -C "$corpus" --no-same-owner
    touch "$corpus/.ok"
  fi
) 9>"$corpus.lock"

# библиотеки зависимостей для биндингов pylocalmapbuilder (CI: --deployer=runtime_deploy; здесь — conanrun.sh)
run_dataset() {  # <корень дерева> <выход json> <лог>
  local root=$1 out=$2 log=$3 run
  run=$(find "$root/build" -name conanrun.sh -path '*Release*' 2>/dev/null | head -1)
  (
    set +u
    [ -n "$run" ] && source "$run"
    cd "$root" && python3 "$tool" "$OLDPWD/$cases" --out "$out" --bags "$corpus"
  ) >"$log" 2>&1
}

mkdir -p build
echo "dataset: корпус $(ls "$corpus" | wc -l) бегов, прогон по $cases"
if ! run_dataset "$PWD" "$PWD/build/dataset.json" build/dataset.log; then
  tail -30 build/dataset.log
  echo "dataset: прогон упал (полный лог build/dataset.log)"
  exit 1
fi

# A/B против текущего master
base=$(git rev-parse --verify -q origin/master 2>/dev/null || true)
if [ -z "$base" ]; then
  echo "dataset: origin/master не найден — A/B против master не снят"
elif [ "$base" = "$(git rev-parse HEAD)" ]; then
  echo "dataset: HEAD = origin/master — A/B не нужен"
else
  base_json="$cache/lmb-dataset/$base.json"
  (
    flock 9
    if [ ! -f "$base_json" ]; then
      echo "dataset: прогона master ${base:0:9} нет в кэше — собираю master (разово на sha)"
      wt=$(mktemp -d)/master
      GIT_LFS_SKIP_SMUDGE=1 git worktree add -q --detach "$wt" "$base"
      trap 'git worktree remove --force "$wt" >/dev/null 2>&1 || true' EXIT
      (cd "$wt" && conan build conan --build=missing -s build_type=Release) >"$cache/lmb-dataset/$base.build.log" 2>&1 \
        && run_dataset "$wt" "$base_json.tmp" "$cache/lmb-dataset/$base.log" \
        && mv "$base_json.tmp" "$base_json" \
        || echo "dataset: master ${base:0:9} не собрался/не прогнался — A/B нет (лог $cache/lmb-dataset/$base.build.log)"
    fi
  ) 9>"$cache/lmb-dataset/$base.lock"
  if [ -f "$base_json" ]; then
    echo "=== A/B: master ${base:0:9} → HEAD $(git rev-parse --short=9 HEAD) (run_dataset --compare) ==="
    python3 "$tool" --compare "$base_json" build/dataset.json || true
  fi
fi

echo "=== гейты корпуса ($gates) ==="
python3 "$tool" --check build/dataset.json "$gates"
