"""Локальный прогон стенда по фикстурам (docs/fixture-stand-spec.md).

Запуск из корня репо:
    .venv/bin/python stand/run_stand.py            # таблица по сценариям
    .venv/bin/python stand/run_stand.py --repeat 3 # гейт стабильности

--repeat N: N прогонов каждого сценария в свежих каталогах + сравнение
артефактов (транскрипты, журнал, снимок стора). Код выхода 0 = стабильно.
"""
import argparse
import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from stand.harness import list_fixtures, load_fixture, normalize_verdicts, run_full  # noqa: E402


def _artifact(res):
    return {"sends": res.sends, "verdicts": normalize_verdicts(res.verdicts), "store": res.store}


async def _main() -> int:
    ap = argparse.ArgumentParser(description="Стенд по фикстурам: сценарии + стабильность")
    ap.add_argument("--repeat", type=int, default=1, help="прогонов каждого сценария")
    args = ap.parse_args()

    all_stable = True
    for fname in list_fixtures():
        scen = load_fixture(fname)
        results = []
        for _ in range(max(1, args.repeat)):
            with tempfile.TemporaryDirectory(prefix="stand-") as td:
                results.append(await run_full(scen, Path(td) / "run"))
        base = _artifact(results[0])
        stable = all(_artifact(r) == base for r in results[1:])
        all_stable = all_stable and stable
        verdicts = ",".join(r["verdict"] for r in results[0].verdicts) or "—"
        flag = "OK " if stable else "DIFF"
        print(f"[{flag}] {scen.get('name', fname):<24} sends={len(results[0].sends)} "
              f"verdicts=[{verdicts}] repeats={args.repeat}")
    print("СТАБИЛЬНОСТЬ:", "идентична" if all_stable else "РАСХОЖДЕНИЯ")
    return 0 if all_stable else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
