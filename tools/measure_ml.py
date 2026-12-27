"""Measure actual offline build responses; --tokens requires a cached o200k_base."""

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.test_diagnostics import CASES  # noqa: E402
from tests.test_short import ShortFixture  # noqa: E402

FILTER = re.compile(
    r"ERROR|FATAL|error:|failed|unowned|unpackaged|sisyphus_check|^Provides:|^E: |^W: |^gear:|No such|^warning:"
)


def responses(fixture):
    """Follow file pages by run and offset without executing suggested text."""
    result = fixture.command("ml", "build")
    raw = result.stdout.rstrip("\n")
    answer = json.loads(raw)
    pages = [raw]
    current = answer
    while current.get("remaining"):
        offset = current["count"] - current["remaining"]
        result = fixture.command(
            "ml", "explain", answer["run"], "--source", "files", "--offset", str(offset)
        )
        raw = result.stdout.rstrip("\n")
        previous = current
        current = json.loads(raw)
        assert current["run"] == answer["run"] and current["status"] == answer["status"]
        assert current["files"] and current.get("remaining", 0) < previous["remaining"]
        pages.append(raw)
    return answer, pages


def measure(encoding=None):
    fixture = ShortFixture()
    fixture.setUp()
    totals = [0] * 6
    calls = 0
    try:
        fixture.staged()
        spec = "altlinux/demo.spec"
        fixture.write(
            spec, "Name: microprofile-openapi-api\nVersion: 4.2\nRelease: alt1\n"
        )
        fixture.git("add", spec)
        log = fixture.tool_dir / "fixture"
        fixture.env["LOG_FIXTURE"] = str(log)
        print("case calls   bytes(tail filter ml)   tokens(tail filter ml)")
        for case in CASES:
            log.write_text("\n".join(case["lines"]) + "\n")
            fixture.env["GEARFLOW_TEST_BUILD_RC"] = str(case["rc"])
            answer, pages = responses(fixture)
            calls += len(pages)
            raw = "\n".join(pages)
            code = case.get("code")
            expected = "blocked" if code == "unpackaged" else "error" if code else "ok"
            assert answer["status"] == expected and answer.get("code") == code, raw
            assert answer["rc"] == case["rc"] and all(
                fact in raw for fact in case["keep"]
            ), raw
            output = (
                fixture.logs / "microprofile-openapi-api" / (answer["run"] + ".log")
            )
            lines = output.read_text().splitlines()[-120:]
            tail = "\n".join(lines)
            filtered = (
                "\n".join([s for s in lines if FILTER.search(s)][:8])[:800]
                or tail[-200:]
            )
            groups = ([tail], [filtered], pages)
            row = [sum(len(text.encode()) for text in group) for group in groups]
            if encoding:
                row += [
                    sum(len(encoding.encode_ordinary(text)) for text in group)
                    for group in groups
                ]
            for i, n in enumerate(row):
                totals[i] += n
            print(code or "ok", len(pages), *row)
            print(raw)
        print("total", calls, *totals[: 6 if encoding else 3])
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tokens", action="store_true")
    encoding = None
    if parser.parse_args().tokens:
        import tiktoken

        encoding = tiktoken.get_encoding("o200k_base")
        print(encoding.name)
    measure(encoding)
