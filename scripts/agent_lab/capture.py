"""Opt-in local CPU inference. No downloads, remote endpoints, or API keys."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import socket
import subprocess
import tempfile
import time

import httpx

from .protocol import (
    SAMPLING,
    SCHEMA,
    header,
    load_cases,
    messages,
    schedule,
    valid_decision,
    validate,
)


def _digest(path: Path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


@contextmanager
def _server(binary: Path, model: Path):
    # This service is temporary, single-slot and bound only to loopback.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with tempfile.TemporaryDirectory() as tmp:
        log = Path(tmp) / "server.log"
        with log.open("wb") as handle:
            process = subprocess.Popen(
                [
                    str(binary),
                    "-m",
                    str(model),
                    "--threads",
                    "4",
                    "--ctx-size",
                    "2048",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--offline",
                    "--no-webui",
                    "--parallel",
                    "1",
                    "-ngl",
                    "0",
                    "--alias",
                    "qf-lab",
                ],
                cwd=tmp,
                stdout=handle,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                with httpx.Client(
                    base_url=f"http://127.0.0.1:{port}",
                    trust_env=False,
                    timeout=60.0,
                    follow_redirects=False,
                ) as client:
                    until = time.monotonic() + 90
                    while time.monotonic() < until:
                        if process.poll() is not None:
                            raise RuntimeError(
                                log.read_text(encoding="utf-8", errors="replace")[-800:]
                            )
                        try:
                            if client.get("/health", timeout=1.0).is_success:
                                break
                        except httpx.TransportError:
                            pass
                        time.sleep(0.25)
                    else:
                        raise TimeoutError("Local llama-server did not become ready")
                    yield client
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()


def infer(client, case, variant, seed, trial="rules"):
    payload = {
        "model": "qf-lab",
        "messages": messages(case, variant, trial),
        "seed": seed,
        **SAMPLING,
        "stream": False,
        "cache_prompt": False,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "decision", "schema": SCHEMA},
        },
    }
    start = time.perf_counter()
    res = client.post("/v1/chat/completions", json=payload)
    elapsed = round((time.perf_counter() - start) * 1000, 2)
    res.raise_for_status()
    body = res.json()
    reply = body["choices"][0]
    try:
        choice = json.loads(reply["message"]["content"])
    except (TypeError, ValueError) as err:
        raise ValueError(
            f"Invalid model JSON for {case['id']}/{variant}/{seed}"
        ) from err
    if reply["finish_reason"] != "stop" or not valid_decision(choice):
        raise ValueError(f"Incomplete model output for {case['id']}/{variant}/{seed}")
    return {
        "case_id": case["id"],
        "variant": variant,
        "seed": seed,
        "choice": choice,
        "input_tokens": body["usage"]["prompt_tokens"],
        "output_tokens": body["usage"]["completion_tokens"],
        "ms": elapsed,
    }


def capture(binary: Path, model: Path, out: Path, trial="rules"):
    binary, model = binary.resolve(strict=True), model.resolve(strict=True)
    if out.exists():
        raise FileExistsError(
            "Choose a new file to keep the previous experiment intact"
        )
    cases = load_cases(trial)
    version = subprocess.run(
        [str(binary), "--version"],
        capture_output=True,
        timeout=30,
        check=True,
        text=True,
        errors="replace",
    )
    stream = {
        **header(cases, trial),
        "source": "llama.cpp",
        "trial": trial,
        "runtime": (version.stdout + version.stderr).strip().splitlines()[0],
        "model_file": model.name,
        "model_sha256": _digest(model),
        "created_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "rows": [],
    }
    tasks = list(schedule(cases))
    out.parent.mkdir(parents=True, exist_ok=True)
    with _server(binary, model) as client:
        for i, (case, variant, seed) in enumerate(tasks, 1):
            obs = infer(client, case, variant, seed, trial)
            stream["rows"].append(obs)
            if i == 1 or i % 12 == 0:
                print(
                    f"{i}/{len(tasks)}  {case['id']}  {variant}  {obs['ms']} ms",
                    flush=True,
                )
    validate(cases, stream)
    with out.open("x", encoding="utf-8") as handle:
        json.dump(stream, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--trial", choices=["rules", "examples", "swap"], default="rules"
    )
    args = parser.parse_args()
    capture(args.server, args.model, args.out, args.trial)
