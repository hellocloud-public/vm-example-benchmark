"""
VM の性能を測るベンチマークのサンプル (このファイル 1 つで動きます)。

Python 3 の標準ライブラリだけを使うので、VM 側には何もインストールしません。
計測はすべて VM の中で行います。手元のマシンは ssh でこのファイルを送って結果を表示する
だけなので、手元の回線やマシンの性能は結果に影響しません。

  測るもの (VM 自身)
    マシン       CPU の種類とコア数、メモリ、仮想化の種類、OS、起動にかかった時間
    CPU          1 コアの速さ、全コアを使ったときの速さ、その間の steal (他の VM に取られた時間)
    メモリ       メモリコピーの速度
    ディスク     連続書き込み / 連続読み出しの速度、4K ランダム読み書きの IOPS と遅延

  測るもの (VM → インターネット)
    レイテンシ         主要なホストへの DNS / TCP / TLS / 最初の 1 バイトまでの時間
    ダウンロード速度   PyTorch の wheel と Hugging Face のモデルを途中まで読む
    アップロード速度   Cloudflare へ

使い方:
  ssh ubuntu@<VM> python3 - < bench.py                         # 全部測る
  ssh ubuntu@<VM> python3 - --json < bench.py > result.json    # 結果を JSON で手元に保存する
  ssh ubuntu@<VM> python3 - --disk-mb 0 < bench.py             # サイズを 0 にした項目は飛ばす
"""

import argparse
import hashlib
import json
import math
import mmap
import os
import platform
import random
import re
import shutil
import socket
import ssl
import statistics
import subprocess
import sys
import threading
import time
import urllib.request

USER_AGENT = "vm-benchmark-example"

LATENCY_TARGETS = [
    "pypi.org",
    "huggingface.co",
    "github.com",
    "s3.ap-northeast-1.amazonaws.com",
    "storage.googleapis.com",
]
DOWNLOAD_TARGETS = {
    # どちらも大きなファイル (約 0.9GB と約 3GB)。指定したサイズだけ読んで打ち切る
    "PyTorch の wheel": "https://download.pytorch.org/whl/cu128/torch-2.8.0%2Bcu128-cp311-cp311-manylinux_2_28_x86_64.whl",
    "Hugging Face のモデル": "https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct/resolve/main/model.safetensors",
}
UPLOAD_URL = "https://speed.cloudflare.com/__up"
TRACE_URL = "https://speed.cloudflare.com/cdn-cgi/trace"  # 通信の出口になっている国と拠点が分かる

MB = 1024 * 1024
BLOCK = 4096  # ランダム読み書きの 1 回のサイズ
CPU_SECONDS = 3  # 全コアを使う計測の長さ
IO_SECONDS = 3  # ランダム読み書きの計測 1 つの長さ
IO_PARALLEL = 16  # ランダム読み書きを並列に行うときのスレッド数


def attempt(measure, *args) -> dict:
    """計測を実行する。失敗したら {"error": ...} を返し、残りの計測は続ける。"""
    try:
        return measure(*args)
    except Exception as error:
        return {"error": f"{type(error).__name__}: {error}"}


def speed(size: int, seconds: float) -> dict:
    return {"bytes": size, "seconds": seconds, "mbps": size * 8 / seconds / 1e6}


# ---------------------------------------------------------------------------
# マシン
# ---------------------------------------------------------------------------
def read_field(path: str, key: str) -> str:
    try:
        with open(path) as file:
            for line in file:
                if line.startswith(key):
                    return line.split(":" if ":" in line else "=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return ""


def run(*command: str) -> str:
    """コマンドの出力を返す。コマンドがない、失敗した、などの場合は空文字列。"""
    try:
        env = dict(os.environ, LC_ALL="C")
        done = subprocess.run(command, capture_output=True, text=True, timeout=10, env=env)
        return done.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def measure_machine() -> dict:
    """CPU、メモリ、仮想化の種類、OS、起動にかかった時間を調べる (Linux 用)。"""
    # 例: Startup finished in 2.1s (kernel) + 9.8s (userspace) = 12.0s
    boot = re.search(r"Startup finished in (.+?) = (\S+)", run("systemd-analyze", "time"))
    return {
        "cpu_model": read_field("/proc/cpuinfo", "model name"),
        "cpu_count": os.cpu_count(),
        "memory_gb": int(read_field("/proc/meminfo", "MemTotal").split()[0]) / 1024 / 1024,
        "virtualization": run("systemd-detect-virt") or "unknown",
        "os": read_field("/etc/os-release", "PRETTY_NAME"),
        "kernel": platform.release(),
        "python": platform.python_version(),
        "boot": {"total": boot.group(2), "detail": boot.group(1)} if boot else None,
    }


# ---------------------------------------------------------------------------
# CPU とメモリ
# ---------------------------------------------------------------------------
def cpu_times() -> tuple:
    """起動してからの CPU 時間の (合計, steal) を返す。steal は他の VM に取られた時間。"""
    with open("/proc/stat") as file:
        fields = [int(value) for value in file.readline().split()[1:]]
    return sum(fields[:8]), fields[7]


def measure_cpu(data: bytes) -> dict:
    """1 コアの速さと、全コアを同時に使ったときの速さを測る。"""
    megabytes = len(data) // MB

    # 1 コア: Python の単純なループと、SHA-256 の計算
    started = time.perf_counter()
    sum(i * i for i in range(10_000_000))
    loop_seconds = time.perf_counter() - started

    started = time.perf_counter()
    for _ in range(4):
        hashlib.sha256(data).digest()
    single = megabytes * 4 / (time.perf_counter() - started)

    # 全コア: コア数ぶんのスレッドで SHA-256 を計算し続ける (hashlib は GIL を放すので並列に走る)
    threads = os.cpu_count() or 1
    rounds = [0] * threads
    deadline = time.perf_counter() + CPU_SECONDS

    def worker(index: int) -> None:
        while time.perf_counter() < deadline:
            hashlib.sha256(data).digest()
            rounds[index] += 1

    total_before, steal_before = cpu_times()
    started = time.perf_counter()
    pool = [threading.Thread(target=worker, args=(index,)) for index in range(threads)]
    for thread in pool:
        thread.start()
    for thread in pool:
        thread.join()
    multi = sum(rounds) * megabytes / (time.perf_counter() - started)
    total_after, steal_after = cpu_times()

    return {
        "python_loop_seconds": loop_seconds,
        "sha256_mb_per_second": single,
        "sha256_all_cores_mb_per_second": multi,
        "threads": threads,
        "scaling": multi / single,  # 1 コアの何倍か。コア数に近いほどよい
        "steal_percent": (steal_after - steal_before) / max(1, total_after - total_before) * 100,
    }


def measure_memory(megabytes: int = 256) -> dict:
    """メモリコピーの速度を測る。3 回のうち最も速かった値を返す。"""
    source = bytearray(os.urandom(MB) * megabytes)
    target = bytearray(len(source))  # 先に確保して触っておき、ページの割り当てを計測に含めない
    target[:] = source
    best = math.inf
    for _ in range(3):
        started = time.perf_counter()
        target[:] = source
        best = min(best, time.perf_counter() - started)
    return {"copy_mb_per_second": megabytes / best}


# ---------------------------------------------------------------------------
# ディスク
# ---------------------------------------------------------------------------
def filesystem_of(path: str) -> dict:
    """path が載っているファイルシステムの種類とデバイスを調べる。"""
    best = {"mount": "", "type": "unknown", "device": "unknown"}
    path = os.path.realpath(path)
    with open("/proc/self/mountinfo") as file:
        for line in file:
            left, right = line.split(" - ", 1)
            mount = left.split()[4]
            inside = path == mount or path.startswith(mount.rstrip("/") + "/")
            if inside and len(mount) >= len(best["mount"]):
                fs_type, device = right.split()[:2]
                best = {"mount": mount, "type": fs_type, "device": device}
    return best


def random_io(path: str, write: bool, parallel: int) -> dict:
    """path のファイルに対して、4K のランダム読み書きを IO_SECONDS 秒続ける。

    ページキャッシュを通さず (O_DIRECT)、書き込みは 1 回ごとにディスクに届くまで待つ (O_DSYNC)。
    """
    flags = os.O_DIRECT | (os.O_WRONLY | os.O_DSYNC if write else os.O_RDONLY)
    fd = os.open(path, flags)
    blocks = os.fstat(fd).st_size // BLOCK
    samples = [[] for _ in range(parallel)]
    errors = []
    deadline = time.perf_counter() + IO_SECONDS

    def worker(index: int) -> None:
        buffer = mmap.mmap(-1, BLOCK)  # O_DIRECT にはアラインされたバッファが必要
        buffer.write(os.urandom(BLOCK))
        picker = random.Random(index)
        try:
            while True:
                offset = picker.randrange(blocks) * BLOCK
                started = time.perf_counter()
                if write:
                    os.pwrite(fd, buffer, offset)
                else:
                    os.preadv(fd, [buffer], offset)
                finished = time.perf_counter()
                samples[index].append(finished - started)
                if finished >= deadline:
                    break
        except OSError as error:
            errors.append(error)

    started = time.perf_counter()
    pool = [threading.Thread(target=worker, args=(index,)) for index in range(parallel)]
    for thread in pool:
        thread.start()
    for thread in pool:
        thread.join()
    elapsed = time.perf_counter() - started
    os.close(fd)
    if errors:
        raise errors[0]

    ms = sorted(seconds * 1000 for worker_samples in samples for seconds in worker_samples)
    return {
        "iops": len(ms) / elapsed,
        "p50_ms": statistics.median(ms),
        "p99_ms": ms[math.ceil(len(ms) * 0.99) - 1],
        "operations": len(ms),
    }


def measure_disk(directory: str, megabytes: int, data: bytes) -> dict:
    """directory にファイルを作り、連続読み書きと 4K ランダム読み書きを測る。"""
    megabytes = max(len(data) // MB, megabytes // (len(data) // MB) * (len(data) // MB))
    size = megabytes * MB
    result = {"directory": os.path.realpath(directory), "megabytes": megabytes}
    result.update(filesystem_of(directory))
    free = shutil.disk_usage(directory).free
    if free < size * 2:
        raise OSError(f"空き容量が足りません (空き {free // MB} MB、必要 {megabytes * 2} MB)")

    path = os.path.join(directory, f"benchmark-{os.getpid()}.tmp")
    try:
        # 連続書き込み: 普通に書き込み、ディスクに届くまで (fsync) を測る
        started = time.perf_counter()
        with open(path, "wb") as file:
            for _ in range(size // len(data)):
                file.write(data)
            file.flush()
            os.fsync(file.fileno())
        result["sequential_write_mb_per_second"] = megabytes / (time.perf_counter() - started)

        def sequential_read() -> dict:
            # 連続読み出し: いま書いた内容がメモリに残っているので、O_DIRECT でディスクから読み直す
            buffer = mmap.mmap(-1, MB)
            fd = os.open(path, os.O_RDONLY | os.O_DIRECT)
            try:
                started = time.perf_counter()
                received = 0
                while received < size:
                    count = os.preadv(fd, [buffer], received)
                    if count <= 0:
                        break
                    received += count
                return {"mb_per_second": received / MB / (time.perf_counter() - started)}
            finally:
                os.close(fd)

        result["sequential_read"] = attempt(sequential_read)
        result["random_read"] = attempt(random_io, path, False, 1)
        result["random_read_parallel"] = attempt(random_io, path, False, IO_PARALLEL)
        result["random_write"] = attempt(random_io, path, True, 1)
        result["random_write_parallel"] = attempt(random_io, path, True, IO_PARALLEL)
    finally:
        if os.path.exists(path):
            os.remove(path)
    return result


# ---------------------------------------------------------------------------
# ネットワーク
# ---------------------------------------------------------------------------
def measure_latency(host: str, tries: int = 5) -> dict:
    """DNS → TCP → TLS → 最初の 1 バイトの順に、各段階にかかった時間の中央値 (ms) を返す。"""
    steps = {"dns": [], "tcp": [], "tls": [], "ttfb": []}
    for _ in range(tries):
        t0 = time.perf_counter()
        ip = socket.getaddrinfo(host, 443, family=socket.AF_INET, type=socket.SOCK_STREAM)[0][4][0]
        t1 = time.perf_counter()
        with socket.create_connection((ip, 443), timeout=10) as raw:
            t2 = time.perf_counter()
            with ssl.create_default_context().wrap_socket(raw, server_hostname=host) as tls:
                t3 = time.perf_counter()
                tls.sendall(f"HEAD / HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
                tls.recv(1)
                t4 = time.perf_counter()
        for step, seconds in zip(steps, (t1 - t0, t2 - t1, t3 - t2, t4 - t3)):
            steps[step].append(seconds)
    return {step: statistics.median(samples) * 1000 for step, samples in steps.items()}


def measure_download(url: str, size: int) -> dict:
    """url から最大 size バイトを 1 本の接続で読む。時間は最初の 1 バイトが届いてから測る。"""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:
        received = len(response.read(1))
        started = time.perf_counter()
        while received < size:
            chunk = response.read(min(MB, size - received))
            if not chunk:
                break
            received += len(chunk)
        return speed(received, time.perf_counter() - started)


def measure_upload(url: str, size: int) -> dict:
    """size バイトのランダムなデータを url に POST する。"""
    request = urllib.request.Request(url, data=os.urandom(size), headers={"User-Agent": USER_AGENT})
    started = time.perf_counter()
    with urllib.request.urlopen(request, timeout=120) as response:
        response.read()
    return speed(size, time.perf_counter() - started)


def measure_egress() -> dict:
    """通信の出口になっている国 (loc) と、最寄りの Cloudflare 拠点 (colo) を調べる。"""
    request = urllib.request.Request(TRACE_URL, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=10) as response:
        trace = dict(line.split("=", 1) for line in response.read().decode().splitlines())
    return {"loc": trace.get("loc"), "colo": trace.get("colo")}


# ---------------------------------------------------------------------------
# 実行と表示 (計測が 1 つ終わるたびに表示する)
# ---------------------------------------------------------------------------
def show_speed(say, label: str, result: dict) -> None:
    if "error" in result:
        say(f"  {label}: 失敗 ({result['error']})")
        return
    megabytes = result["bytes"] / MB
    say(
        f"  {label}: {result['mbps']:.0f} Mbps"
        f" ({megabytes / result['seconds']:.1f} MB/s、{megabytes:.0f} MB を {result['seconds']:.2f} 秒)"
    )


def show_random_io(say, label: str, result: dict) -> None:
    if "error" in result:
        say(f"  {label}: 失敗 ({result['error']})")
    else:
        say(f"  {label}: {result['iops']:.0f} IOPS (p50 {result['p50_ms']:.2f} ms / p99 {result['p99_ms']:.2f} ms)")


def main() -> None:
    parser = argparse.ArgumentParser(description="VM の性能を測る")
    parser.add_argument("--disk-mb", type=int, default=1024, help="ディスクの計測に使うファイルのサイズ")
    parser.add_argument("--dir", default=".", help="ディスクの計測に使うディレクトリ")
    parser.add_argument("--download-mb", type=int, default=300, help="ダウンロードするサイズ")
    parser.add_argument("--upload-mb", type=int, default=25, help="アップロードするサイズ")
    parser.add_argument("--json", action="store_true", help="結果を JSON で標準出力に出す (表示は標準エラーに出す)")
    args = parser.parse_args()

    def say(line: str = "") -> None:
        print(line, file=sys.stderr if args.json else sys.stdout, flush=True)

    results = {"measured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "hostname": socket.gethostname()}
    data = os.urandom(64 * MB)  # CPU とディスクの計測で使い回すデータ

    machine = results["machine"] = measure_machine()
    say("== マシン ==")
    say(f"  CPU: {machine['cpu_model'] or 'unknown'} ({machine['cpu_count']} コア)")
    say(f"  メモリ: {machine['memory_gb']:.1f} GB")
    say(f"  仮想化: {machine['virtualization']}")
    say(f"  OS: {machine['os']} (kernel {machine['kernel']}、Python {machine['python']})")
    if machine["boot"]:
        say(f"  起動にかかった時間: {machine['boot']['total']} ({machine['boot']['detail']})")

    cpu = results["cpu"] = measure_cpu(data)
    memory = results["memory"] = measure_memory()
    say("\n== CPU とメモリ ==")
    say(f"  1 コア: Python のループ 1000 万回 {cpu['python_loop_seconds']:.2f} 秒、SHA-256 {cpu['sha256_mb_per_second']:.0f} MB/s")
    say(
        f"  全コア ({cpu['threads']} スレッド): SHA-256 {cpu['sha256_all_cores_mb_per_second']:.0f} MB/s"
        f" (1 コアの {cpu['scaling']:.1f} 倍)、steal {cpu['steal_percent']:.1f}%"
    )
    say(f"  メモリコピー: {memory['copy_mb_per_second']:.0f} MB/s")

    if args.disk_mb > 0:
        disk = results["disk"] = attempt(measure_disk, args.dir, args.disk_mb, data)
        say("\n== ディスク ==")
        if "error" in disk:
            say(f"  失敗 ({disk['error']})")
        else:
            say(f"  場所: {disk['directory']} ({disk['type']}、{disk['device']}、{disk['megabytes']} MB のファイルで計測)")
            say(f"  連続書き込み (fsync まで): {disk['sequential_write_mb_per_second']:.0f} MB/s")
            if "error" in disk["sequential_read"]:
                say(f"  連続読み出し: 失敗 ({disk['sequential_read']['error']})")
            else:
                say(f"  連続読み出し (キャッシュを通さない): {disk['sequential_read']['mb_per_second']:.0f} MB/s")
            show_random_io(say, "4K ランダム読み出し (1 つずつ)", disk["random_read"])
            show_random_io(say, f"4K ランダム読み出し ({IO_PARALLEL} 並列)", disk["random_read_parallel"])
            show_random_io(say, "4K ランダム書き込み (1 つずつ、毎回 sync)", disk["random_write"])
            show_random_io(say, f"4K ランダム書き込み ({IO_PARALLEL} 並列、毎回 sync)", disk["random_write_parallel"])
    del data

    say("\n== VM → インターネット ==")
    net = results["network"] = {"egress": attempt(measure_egress), "latency": {}, "download": {}, "upload": {}}
    if "error" in net["egress"]:
        say(f"  通信の出口: 不明 ({net['egress']['error']})")
    else:
        say(f"  通信の出口: {net['egress']['loc']} (最寄りの Cloudflare 拠点 {net['egress']['colo']})")
    say("  レイテンシ (5 回の中央値、ms)")
    say(f"    {'ホスト':<32}{'DNS':>7}{'TCP':>7}{'TLS':>7}{'TTFB':>7}")
    for host in LATENCY_TARGETS:
        latency = net["latency"][host] = attempt(measure_latency, host)
        if "error" in latency:
            say(f"    {host:<35}失敗 ({latency['error']})")
        else:
            cells = "".join(f"{latency[step]:>7.1f}" for step in ("dns", "tcp", "tls", "ttfb"))
            say(f"    {host:<35}{cells}")
    if args.download_mb > 0:
        for name, url in DOWNLOAD_TARGETS.items():
            net["download"][name] = attempt(measure_download, url, args.download_mb * MB)
            show_speed(say, f"ダウンロード {name}", net["download"][name])
    if args.upload_mb > 0:
        net["upload"]["Cloudflare"] = attempt(measure_upload, UPLOAD_URL, args.upload_mb * MB)
        show_speed(say, "アップロード Cloudflare", net["upload"]["Cloudflare"])

    if args.json:
        json.dump(results, sys.stdout, ensure_ascii=False, indent=2)
        print()


if __name__ == "__main__":
    main()
