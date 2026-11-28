"""GPU のメタ情報と性能を測る。GPU を 1 枚ずつ順に測る。結果は JSON で標準出力、経過は標準エラー。

torch と torchvision が必要 (計測したときは torch 2.9.1+cu128、torchvision 0.24.1+cu128)。

使い方:
  ssh ubuntu@<VM> <torch の入った python> - < gpu_bench.py > gpu.json
"""

import json
import re
import subprocess
import sys
import threading
import time

import torch
import torchvision

SECONDS = 8.0
FIELDS = [
    "index", "name", "memory.total", "driver_version", "vbios_version", "pci.bus_id",
    "pcie.link.gen.max", "pcie.link.gen.current", "pcie.link.width.max", "pcie.link.width.current",
    "power.limit", "power.default_limit", "power.max_limit", "temperature.gpu",
    "compute_mode", "persistence_mode", "ecc.mode.current",
]


def say(*parts):
    print(*parts, file=sys.stderr, flush=True)


def smi(fields, index=None):
    command = ["nvidia-smi", f"--query-gpu={','.join(fields)}", "--format=csv,noheader,nounits"]
    if index is not None:
        command += ["-i", str(index)]
    lines = subprocess.run(command, capture_output=True, text=True, timeout=20).stdout.strip().splitlines()
    return [dict(zip(fields, [cell.strip() for cell in line.split(",")])) for line in lines]


class Sampler:
    """計測中の消費電力・温度・使用率を 1 秒ごとに記録する。"""

    def __init__(self, index):
        self.index, self.samples, self.stop = index, [], threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True)

    def loop(self):
        while not self.stop.is_set():
            try:
                row = smi(["power.draw", "temperature.gpu", "utilization.gpu", "clocks.gr"], self.index)[0]
                self.samples.append({key: float(value) for key, value in row.items()})
            except Exception:  # noqa: BLE001
                pass
            self.stop.wait(1.0)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join()

    def summary(self):
        if not self.samples:
            return {}
        column = lambda key: [sample[key] for sample in self.samples]
        return {
            "power_w_mean": sum(column("power.draw")) / len(self.samples),
            "power_w_max": max(column("power.draw")),
            "temperature_c_max": max(column("temperature.gpu")),
            "utilization_percent_mean": sum(column("utilization.gpu")) / len(self.samples),
            "clock_mhz_min": min(column("clocks.gr")),
            "clock_mhz_max": max(column("clocks.gr")),
        }


def timed(step, device, warmup=3):
    """step() を SECONDS 秒くり返し、1 秒あたりの回数を返す。"""
    for _ in range(warmup):
        step()
    torch.cuda.synchronize(device)
    count, started = 0, time.perf_counter()
    while time.perf_counter() - started < SECONDS:
        step()
        count += 1
        if count % 5 == 0:
            torch.cuda.synchronize(device)
    torch.cuda.synchronize(device)
    return count / (time.perf_counter() - started)


def matmul(device, dtype, n=8192):
    a = torch.randn(n, n, device=device, dtype=dtype)
    b = torch.randn(n, n, device=device, dtype=dtype)
    rate = timed(lambda: a @ b, device)
    return 2 * n**3 * rate / 1e12  # TFLOPS


def resnet_train(device, batch=128):
    model = torchvision.models.resnet50().to(device, memory_format=torch.channels_last)
    optimizer = torch.optim.SGD(model.parameters(), lr=0.01, momentum=0.9)
    images = torch.randn(batch, 3, 224, 224, device=device).contiguous(memory_format=torch.channels_last)
    labels = torch.randint(0, 1000, (batch,), device=device)

    def step():
        with torch.autocast("cuda", dtype=torch.bfloat16):
            loss = torch.nn.functional.cross_entropy(model(images), labels)
        optimizer.zero_grad(set_to_none=True)
        loss.backward()
        optimizer.step()

    return timed(step, device) * batch


def resnet_infer(device, batch=256):
    model = torchvision.models.resnet50().to(device, memory_format=torch.channels_last).half().eval()
    images = torch.randn(batch, 3, 224, 224, device=device).half().contiguous(memory_format=torch.channels_last)
    with torch.inference_mode():
        return timed(lambda: model(images), device) * batch


def transformer(device, train, batch=16, length=1024, width=1024, layers=12, heads=16):
    layer = torch.nn.TransformerEncoderLayer(width, heads, width * 4, dropout=0.0, batch_first=True, norm_first=True)
    model = torch.nn.TransformerEncoder(layer, layers, enable_nested_tensor=False).to(device)
    x = torch.randn(batch, length, width, device=device)
    if train:
        optimizer = torch.optim.AdamW(model.parameters(), lr=1e-4)

        def step():
            with torch.autocast("cuda", dtype=torch.bfloat16):
                loss = model(x).float().pow(2).mean()
            optimizer.zero_grad(set_to_none=True)
            loss.backward()
            optimizer.step()

        return timed(step, device) * batch * length
    model.eval()
    with torch.inference_mode(), torch.autocast("cuda", dtype=torch.bfloat16):
        return timed(lambda: model(x), device) * batch * length


def copies(device, gigabytes=4):
    size = gigabytes * 1024**3
    on_gpu = torch.empty(size, dtype=torch.uint8, device=device).random_()
    other = torch.empty_like(on_gpu)
    pinned = torch.empty(size, dtype=torch.uint8).pin_memory()
    pinned.random_()

    def best(step):
        times = []
        for _ in range(4):
            torch.cuda.synchronize(device)
            started = time.perf_counter()
            step()
            torch.cuda.synchronize(device)
            times.append(time.perf_counter() - started)
        return gigabytes / min(times[1:])

    return {
        "gpu_to_gpu_same_device_gb_per_second": best(lambda: other.copy_(on_gpu)),
        "host_pinned_to_gpu_gb_per_second": best(lambda: on_gpu.copy_(pinned, non_blocking=True)),
        "gpu_to_host_pinned_gb_per_second": best(lambda: pinned.copy_(on_gpu, non_blocking=True)),
    }


def measure(index):
    device = torch.device(f"cuda:{index}")
    properties = torch.cuda.get_device_properties(index)
    result = {
        "torch_name": properties.name,
        "compute_capability": f"{properties.major}.{properties.minor}",
        "total_memory_gb": properties.total_memory / 1024**3,
        "multi_processor_count": properties.multi_processor_count,
    }
    torch.backends.cuda.matmul.allow_tf32 = False
    torch.backends.cudnn.allow_tf32 = False
    torch.backends.cudnn.benchmark = True
    tests = {
        "matmul_fp32_tflops": lambda: matmul(device, torch.float32),
        "matmul_fp16_tflops": lambda: matmul(device, torch.float16),
        "matmul_bf16_tflops": lambda: matmul(device, torch.bfloat16),
        "resnet50_train_bf16_images_per_second": lambda: resnet_train(device),
        "resnet50_infer_fp16_images_per_second": lambda: resnet_infer(device),
        "transformer_train_bf16_tokens_per_second": lambda: transformer(device, True),
        "transformer_infer_bf16_tokens_per_second": lambda: transformer(device, False),
        "copy": lambda: copies(device),
    }
    with Sampler(index) as sampler:
        for name, test in tests.items():
            try:
                result[name] = test()
            except Exception as error:  # noqa: BLE001
                result[name] = {"error": f"{type(error).__name__}: {error}"}
            say(f"  gpu{index} {name}: {result[name]}")
            torch.cuda.empty_cache()
    result["during_load"] = sampler.summary()
    return result


def main():
    header = subprocess.run(["nvidia-smi"], capture_output=True, text=True, timeout=20).stdout
    # ドライバによって "CUDA Version: 13.2" と "CUDA UMD Version: 13.4" の 2 通りの書き方がある
    cuda = re.search(r"CUDA (?:UMD )?Version:\s*([\d.]+)", header)
    results = {
        "nvidia_smi": smi(FIELDS),
        "driver_cuda_version": cuda.group(1) if cuda else None,
        "torch": torch.__version__,
        "torch_cuda": torch.version.cuda,
        "cudnn": torch.backends.cudnn.version(),
        "torchvision": torchvision.__version__,
        "gpu_count": torch.cuda.device_count(),
        "gpus": {},
    }
    say(json.dumps(results["nvidia_smi"], indent=1))
    for index in range(torch.cuda.device_count()):
        results["gpus"][str(index)] = measure(index)
    json.dump(results, sys.stdout, ensure_ascii=False, indent=1)


main()
