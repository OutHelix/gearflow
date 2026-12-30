"""Exercise the release executable outside the checkout, without Python on PATH."""

import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path


def check(binary):
    with tempfile.TemporaryDirectory(prefix="gearflow binary ") as directory:
        root = Path(directory) / "package"
        root.mkdir()
        tools = Path(directory) / "bin"
        tools.mkdir()
        for name in ("bash", "sh", "git", "dirname", "cat"):
            location = shutil.which(name)
            if location is None:
                raise RuntimeError(f"Required test tool not found: {name}")
            (tools / name).symlink_to(location)
        env = dict(
            os.environ,
            PATH=str(tools),
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_AUTHOR_NAME="Binary check",
            GIT_AUTHOR_EMAIL="check@example.invalid",
            GIT_COMMITTER_NAME="Binary check",
            GIT_COMMITTER_EMAIL="check@example.invalid",
        )
        for key in (
            "PYTHONPATH",
            "PYTHONHOME",
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_INDEX_FILE",
            "GIT_COMMON_DIR",
        ):
            env.pop(key, None)

        def run(*args, expected=0, input=None, program=binary):
            result = subprocess.run(
                [str(program), *args],
                cwd=root,
                env=env,
                input=input,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode != expected:
                raise AssertionError(
                    (args, result.returncode, result.stdout, result.stderr)
                )
            return result

        assert run("--version").stdout.startswith("gearflow ")
        assert "build" in json.loads(run("ml", "info").stdout)["operations"]
        assert "--target" in json.loads(run("ml", "info", "build").stdout)["params"]
        for op in ("build", "status", "diagnose"):
            assert "--brief" in json.loads(run("ml", "info", op).stdout)["params"]
        assert "--target" in run("build", "--help").stdout
        assert "-m" in json.loads(run("ml", "info", "task", "list").stdout)["params"]
        assert "ID" in json.loads(run("ml", "info", "task", "errors").stdout)["params"]
        for flag in ("--compact", "--failed", "--until-finished"):
            assert flag in run("task", "show", "--help").stdout
        assert (
            json.loads(run("ml", "build", "--mode", "bad", expected=2).stdout)["code"]
            == "arguments"
        )
        for args in (
            ("--help",),
            ("check", "--help"),
            ("task", "show", "--help"),
            ("update", "--help"),
            ("build", "--help"),
            ("publish", "--help"),
            ("workflow-help",),
        ):
            run(*args)

        def git(*args):
            return run(*args, program=tools / "git").stdout.strip()

        git("init", "-b", "sisyphus")
        (root / ".gear").mkdir()
        (root / ".gear/rules").write_text("tar: .\n")
        (root / "source.txt").write_text("original\n")
        git("add", "-A")
        git("-c", "commit.gpgsign=false", "commit", "-m", "fixture")
        (root / "source.txt").write_text("prepared\n")

        # This is the same self-invocation used from the packaged Bash workflow.
        run("-m", "gearflow.services", "stage")
        assert git("diff", "--cached", "--name-only") == "source.txt"
        run("progress", str(root))
        for name, body in (
            (
                "gear",
                'printf "stdout marker\\n"; printf "stderr marker\\n" >&2; exec hsh',
            ),
            ("hsh", 'exit "$BUILD_STATUS"'),
        ):
            target = tools / name
            target.write_text("#!/bin/sh\nset -eu\n" + body + "\n")
            target.chmod(0o755)
        log = root / "build.log"
        for status in (43, 0):
            env["BUILD_STATUS"] = str(status)
            result = run("build", str(root), "--log", str(log), expected=status)
            assert not result.stdout and not result.stderr
            assert log.read_text() == "stdout marker\nstderr marker\n"
            assert "build.log" not in git("diff", "--cached", "--name-only")

        with tempfile.TemporaryDirectory() as external:
            env.update(
                GEARFLOW_LOG_ROOT=external + "/logs",
                GEARFLOW_WORKDIR=external + "/work",
                XDG_STATE_HOME=external,
            )
            (root / "demo.spec").write_text(
                "Name: demo\nVersion: 1\nRelease: alt1\n%build\ntrue\n"
            )
            git("add", "demo.spec")
            (tools / "gear").write_text(
                "#!/bin/sh\necho 'Wrote: /demo.rpm'\necho 'sisyphus_check: passed'\n"
            )
            assert json.loads(run("ml", "status").stdout)["package"] == "demo"
            section = json.loads(run("ml", "spec", "--section", "build").stdout)
            assert section["lines"] == [[4, "%build"], [5, "true"]]
            build = json.loads(run("ml", "build").stdout)
            assert build["rpms"] == 1
            assert json.loads(run("ml", "status", "--brief").stdout)["index"] > 0
            assert (
                json.loads(run("ml", "diagnose", "last", "--brief").stdout)["rc"] == 0
            )
            build = json.loads(run("ml", "build", "--brief").stdout)
            assert build["rpms"] == 1
            assert json.loads(run("ml", "diagnose", "last").stdout)["rc"] == 0
            history = json.loads(run("ml", "runs", "--package", "demo").stdout)
            assert history["runs"][0]["run"] == build["run"]
            fields = json.loads(run("ml", "spec", "--field", "Name").stdout)
            assert fields["lines"] == [[1, "Name: demo"]]
            assert (
                json.loads(run("ml", "explain", "last").stdout)["run"] == build["run"]
            )
            assert json.loads(run("ml", "diff", "--staged").stdout)["count"] == 0
            assert "sisyphus_check: passed" in run("log", "-f").stdout
            assert Path(
                json.loads(run("ml", "explain", build["run"]).stdout)["log"]
            ).exists()
            assert "OK" in run("build").stdout
            (tools / "gear").write_text(
                "#!/bin/sh\necho 'Installed (but unpackaged) file(s) found:'\n"
                "echo /usr/demo\necho 'sisyphus_check: passed'\n"
            )
            blocked = json.loads(run("ml", "build", "--log-path", expected=3).stdout)
            assert blocked["rc"] == 0 and blocked["files"] == ["/usr/demo"]
            again = json.loads(run("ml", "build", expected=3).stdout)
            assert again["same_as"] == blocked["run"]
            old = json.loads(
                run("ml", "diagnose", "--log", blocked["log"], expected=3).stdout
            )
            assert "rc" not in old and old["code"] == "unpackaged"
            refused = run(
                "ml", "publish", "--gitery-only", "--run", blocked["run"], expected=3
            )
            assert json.loads(refused.stdout)["code"] == "unpackaged"
            assert "unpackaged" in run("diagnose", blocked["run"], expected=3).stdout

        # Exercise frozen multiprocessing against a local rejecting HTTPS proxy.
        # It must return the HTTP error, without recursion or external requests.
        requests = []

        class Proxy(http.server.BaseHTTPRequestHandler):
            def do_CONNECT(self):
                requests.append(self.path)
                self.send_error(403, "Offline binary check")

            def log_message(self, *args):
                pass

        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Proxy) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            proxy = f"http://127.0.0.1:{server.server_port}"
            env.update(https_proxy=proxy, HTTPS_PROXY=proxy, no_proxy="", NO_PROXY="")
            try:
                result = run(
                    "task", "-m", "scala", "--json", "--timeout", "5", expected=1
                )
                assert requests and "403" in result.stderr, result.stderr
                assert "worker exited" not in result.stderr, result.stderr
                for params in (("list", "-m", "scala"), ("errors", "437142")):
                    result = run("ml", "task", *params, "--timeout", "5", expected=4)
                    assert not result.stderr, result.stderr
                    reply = json.loads(result.stdout)
                    assert reply["op"] == "task " + params[0]
                    assert reply["code"] == "task_api_unavailable", reply
            finally:
                server.shutdown()
                thread.join()
    print("Standalone binary checks passed (no Python on PATH).")


if __name__ == "__main__":
    check(Path(sys.argv[1]).resolve(strict=True))
