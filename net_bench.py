"""サーバー → インターネットの転送速度を、時間を決めて繰り返し測る (標準ライブラリのみ)。

ダウンロード: 各 URL を「接続 1 本」と「接続 8 本」で SECONDS 秒ずつ読み続け、立ち上がりを除いた区間の速度を出す。
アップロード: Cloudflare へ「100 MB を 1 本」と「50 MB を 8 本同時」で送る。
全体を ROUNDS 回繰り返す。結果は JSON で標準出力、経過は標準エラー。

使い方:
  ssh ubuntu@<VM> python3 - < net_bench.py > net.json
"""

import json
import os
import sys
import threading
import time
import urllib.request

UA = "vm-benchmark-example"
MB = 1024 * 1024
ROUNDS = 3
WARMUP = 2.0
SECONDS = 8.0
PARALLEL = 8


def say(*parts):
    print(*parts, file=sys.stderr, flush=True)


def get(url, headers=None, timeout=30):
    request = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    return urllib.request.urlopen(request, timeout=timeout)


def pypi_wheel():
    """PyPI (Fastly) にある torch の一番大きい linux x86_64 wheel の URL。"""
    with get("https://pypi.org/pypi/torch/json") as response:
        files = json.load(response)["urls"]
    files = [f for f in files if "manylinux" in f["filename"] and "x86_64" in f["filename"]]
    return max(files, key=lambda f: f["size"])["url"]


def download(url, connections):
    counts = [0] * connections
    errors = []
    stop = threading.Event()

    def worker(index):
        buffer = bytearray(MB)
        offset = index * 64 * MB  # 接続ごとに別の位置から読む
        try:
            while not stop.is_set():
                with get(url, {"Range": f"bytes={offset}-"}) as response:
                    while not stop.is_set():
                        n = response.readinto(buffer)
                        if not n:
                            break
                        counts[index] += n
                offset = 0  # 最後まで読んだら先頭から
        except Exception as error:  # noqa: BLE001
            errors.append(f"{type(error).__name__}: {error}")

    pool = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(connections)]
    for thread in pool:
        thread.start()
    time.sleep(WARMUP)
    t0, b0 = time.perf_counter(), sum(counts)
    time.sleep(SECONDS)
    t1, b1 = time.perf_counter(), sum(counts)
    stop.set()
    for thread in pool:
        thread.join(timeout=5)
    result = {"connections": connections, "bytes": b1 - b0, "seconds": t1 - t0, "mbps": (b1 - b0) * 8 / (t1 - t0) / 1e6}
    if errors:
        result["errors"] = errors[:3]
    return result


def upload(url, size, connections):
    data = os.urandom(size)
    errors = []

    def worker():
        try:
            request = urllib.request.Request(url, data=data, headers={"User-Agent": UA})
            with urllib.request.urlopen(request, timeout=180) as response:
                response.read()
        except Exception as error:  # noqa: BLE001
            errors.append(f"{type(error).__name__}: {error}")

    pool = [threading.Thread(target=worker) for _ in range(connections)]
    started = time.perf_counter()
    for thread in pool:
        thread.start()
    for thread in pool:
        thread.join()
    seconds = time.perf_counter() - started
    sent = size * (connections - len(errors))
    result = {"connections": connections, "bytes": sent, "seconds": seconds, "mbps": sent * 8 / seconds / 1e6}
    if errors:
        result["errors"] = errors[:3]
    return result


def main():
    with get("https://speed.cloudflare.com/cdn-cgi/trace") as response:
        trace = dict(line.split("=", 1) for line in response.read().decode().splitlines())
    results = {"egress": {"loc": trace.get("loc"), "colo": trace.get("colo")}, "download": {}, "upload": {}}
    say("egress", results["egress"])

    targets = {
        "PyTorch wheel (download.pytorch.org)": "https://download.pytorch.org/whl/cu128/torch-2.8.0%2Bcu128-cp311-cp311-manylinux_2_28_x86_64.whl",
        "Hugging Face model (huggingface.co)": "https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct/resolve/main/model.safetensors",
        "PyPI wheel (files.pythonhosted.org)": pypi_wheel(),
    }
    for round_index in range(ROUNDS):
        for name, url in targets.items():
            for connections in (1, PARALLEL):
                try:
                    result = download(url, connections)
                except Exception as error:  # noqa: BLE001
                    result = {"connections": connections, "error": f"{type(error).__name__}: {error}"}
                results["download"].setdefault(name, []).append(result)
                say(f"round {round_index + 1} DL {name} x{connections}: {result.get('mbps', 0):.0f} Mbps {result.get('errors') or result.get('error') or ''}")
        for size, connections in ((100 * MB, 1), (50 * MB, PARALLEL)):
            result = upload("https://speed.cloudflare.com/__up", size, connections)
            results["upload"].setdefault("Cloudflare", []).append(result)
            say(f"round {round_index + 1} UL Cloudflare x{connections}: {result['mbps']:.0f} Mbps {result.get('errors') or ''}")
    json.dump(results, sys.stdout, ensure_ascii=False, indent=1)


main()
