"""Run mypy and reject diagnostics beyond the checked-in backlog."""

import json
from collections import Counter
from pathlib import Path

from mypy import api


def main() -> int:
    output, errors, status = api.run(
        ["--platform", "linux", "--output", "json", "--no-error-summary", "src"]
    )
    if errors or status not in (0, 1):
        print(output + errors, end="")
        return status or 1

    baseline_path = Path(__file__).with_name("mypy-baseline.txt")
    baseline = Counter(baseline_path.read_text(encoding="utf-8").splitlines())
    new_errors = 0
    for line in output.splitlines():
        try:
            diagnostic = json.loads(line)
        except json.JSONDecodeError:
            print(f"Unexpected mypy output: {line}")
            return status or 1
        if diagnostic["severity"] != "error":
            continue
        path = diagnostic["file"].replace("\\", "/")
        entry = f"{path}: [{diagnostic['code']}] {diagnostic['message']}"
        if baseline[entry] > 0:
            baseline[entry] -= 1
            continue
        print(
            f"{path}:{diagnostic['line']}: {diagnostic['message']} [{diagnostic['code']}]"
        )
        new_errors += 1

    if new_errors:
        print(f"mypy found {new_errors} error(s) outside the baseline")
        return 1
    print("mypy found no errors outside the baseline")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
