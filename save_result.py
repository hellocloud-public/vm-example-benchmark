"""計測結果の JSON を 1 つにまとめて results/ に保存する (手元で実行する。標準ライブラリのみ)。

保存先は results/v<スキーマのバージョン>/yyyy-mm-dd-hh-mm-<名前>.json (保存した時刻、手元のタイムゾーン)。
中身の形式は benchmark-result-schema/v<スキーマのバージョン>.json にあります。results/ は .gitignore に入っています。
形式を変えるときは SCHEMA_VERSION を上げ、新しいスキーマを benchmark-result-schema/ に足します (古いものは残す)。

使い方:
  python3 save_result.py <名前> --bench bench.json --net net.json --gpu gpu.json --note "メモ"
"""

import argparse
import json
import os
import re
import time

SCHEMA_VERSION = 1


def load(path):
    with open(path) as file:
        return json.load(file)


def main() -> None:
    parser = argparse.ArgumentParser(description="計測結果を 1 つの JSON にまとめて保存する")
    parser.add_argument("name", help="計測対象の名前 (英小文字・数字・ハイフン。例: hellocloud-rtxpro6000x2)")
    parser.add_argument("--bench", help="bench.py --json の出力")
    parser.add_argument("--net", help="net_bench.py の出力")
    parser.add_argument("--gpu", help="gpu_bench.py の出力")
    parser.add_argument("--note", action="append", default=[], help="結果に残すメモ (何度でも指定できる)")
    parser.add_argument("--dir", default="results", help="保存先のディレクトリ (この下に v<スキーマのバージョン>/ を作る)")
    args = parser.parse_args()

    if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", args.name):
        parser.error("名前は英小文字・数字・ハイフンだけにしてください")
    if not (args.bench or args.net or args.gpu):
        parser.error("--bench / --net / --gpu のどれかを指定してください")

    result = {
        "schema_version": SCHEMA_VERSION,
        "name": args.name,
        "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "notes": args.note,
    }
    for key, path in (("bench", args.bench), ("network_transfer", args.net), ("gpu", args.gpu)):
        if path:
            result[key] = load(path)

    directory = os.path.join(args.dir, f"v{SCHEMA_VERSION}")
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, f"{time.strftime('%Y-%m-%d-%H-%M')}-{args.name}.json")
    with open(path, "w") as file:
        json.dump(result, file, ensure_ascii=False, indent=2)
        file.write("\n")
    print(path)


if __name__ == "__main__":
    main()
