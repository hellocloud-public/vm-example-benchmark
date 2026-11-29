# VM のベンチマークサンプル

VM (リモートのサーバー) の性能を測るサンプルです。基本の計測は `bench.py` だけで行い、GPU は使いません。転送速度を詳しく測る `net_bench.py` と、GPU を測る `gpu_bench.py` は[下](#転送速度と-gpu-を詳しく測る)で説明します。

[HelloCloud](https://hello.ai/cloud/) の VM 向けですが、Python 3 が入っている Linux ならどこでも動きます。標準ライブラリだけを使うので、VM 側には何もインストールしません。

計測はすべて VM の中で行います。手元のマシンは ssh で `bench.py` を送って結果を表示するだけなので、手元の回線やマシンの性能は結果に影響しません。

サーバーレス基盤を測る場合は [serverless-example-network-benchmark](https://github.com/hellocloud-public/serverless-example-network-benchmark) を使ってください。ネットワークの計測内容は同じなので、結果をそのまま比べられます。

## 測るもの

| 項目 | 内容 |
| --- | --- |
| マシン | CPU の種類とコア数、メモリ、コンテナの割り当て (cgroup)、仮想化の種類、OS、起動にかかった時間 |
| CPU | 1 コアの速さと全コアを同時に使ったときの速さ (SHA-256 と zlib 圧縮)、その間の steal (他の VM に取られた時間) |
| メモリ | メモリの帯域。コピー (memmove) と書き込み (memset) を、1 スレッドと全コアで |
| ディスク (連続) | 連続読み書きの帯域。キャッシュを通さず (O_DIRECT) 1 MB ずつ、1 本の場合と 8 並列の場合。ほかにキャッシュ経由の書き込み (fsync まで) |
| ディスク (ランダム) | 4K ランダム読み出し・書き込みの IOPS と遅延。1 つずつの場合と 16 並列の場合 |
| レイテンシ | VM から PyPI、Hugging Face、GitHub、S3、GCS への DNS / TCP / TLS / TTFB |
| ダウンロード速度 | VM から PyTorch の wheel と Hugging Face のモデルを 300 MB ずつ読む |
| アップロード速度 | VM から Cloudflare へ 25 MB を送る |

## 動かし方

手元から ssh で `bench.py` を送って実行します。VM にファイルは残りません。

```bash
ssh ubuntu@<VM> python3 - < bench.py                        # 全部測る (1〜2 分)
ssh ubuntu@<VM> python3 - --json < bench.py > result.json   # 結果を JSON で手元に保存する
```

踏み台を経由する場合は、いつもの ssh のオプションをそのまま付けます。

```bash
ssh -J <踏み台のユーザー>@<踏み台> ubuntu@<VM> python3 - < bench.py
```

VM にログインして直接実行することもできます。

```bash
python3 bench.py
```

サイズと場所はオプションで変えられます。0 にした項目は飛ばします。

```bash
ssh ubuntu@<VM> python3 - --dir /mnt/data < bench.py                    # 追加したディスクを測る
ssh ubuntu@<VM> python3 - --download-mb 0 --upload-mb 0 < bench.py      # 転送速度は測らない
```

| オプション | 既定値 | 内容 |
| --- | --- | --- |
| `--disk-mb` | 1024 | ディスクの計測に使うファイルのサイズ |
| `--dir` | `.` | ディスクの計測に使うディレクトリ (ssh 経由ならホームディレクトリ) |
| `--download-mb` | 300 | ダウンロードするサイズ |
| `--upload-mb` | 25 | アップロードするサイズ |
| `--json` | なし | 結果を JSON で標準出力に出す (表示は標準エラーに出す) |

## 出力例

HelloCloud の VM (2 コア、メモリ 4 GB、東京) で実行した例です。この例は CPU・メモリ・ディスクの項目を増やす前のものです。いまの `bench.py` では、zlib 圧縮、メモリの書き込みと全コアの帯域、O_DIRECT の連続読み書き (1 本と 8 並列) の行が増えます。

```text
== マシン ==
  CPU: Intel Xeon Processor (GraniteRapids) (2 コア)
  メモリ: 3.8 GB
  仮想化: kvm
  OS: Ubuntu 24.04.5 LTS (kernel 6.8.0-151-generic、Python 3.12.3)
  起動にかかった時間: 8.415s (1.685s (kernel) + 6.730s (userspace))

== CPU とメモリ ==
  1 コア: Python のループ 1000 万回 0.35 秒、SHA-256 1672 MB/s
  全コア (2 スレッド): SHA-256 3528 MB/s (1 コアの 2.1 倍)、steal 0.0%
  メモリコピー: 16300 MB/s

== ディスク ==
  場所: /home/ubuntu (ext4、/dev/vda1、1024 MB のファイルで計測)
  連続書き込み (fsync まで): 1805 MB/s
  連続読み出し (キャッシュを通さない): 3219 MB/s
  4K ランダム読み出し (1 つずつ): 8319 IOPS (p50 0.12 ms / p99 0.18 ms)
  4K ランダム読み出し (16 並列): 124574 IOPS (p50 0.12 ms / p99 0.28 ms)
  4K ランダム書き込み (1 つずつ、毎回 sync): 2800 IOPS (p50 0.33 ms / p99 0.71 ms)
  4K ランダム書き込み (16 並列、毎回 sync): 21341 IOPS (p50 0.76 ms / p99 1.20 ms)

== VM → インターネット ==
  通信の出口: JP (最寄りの Cloudflare 拠点 NRT)
  レイテンシ (5 回の中央値、ms)
    ホスト                                 DNS    TCP    TLS   TTFB
    pypi.org                               0.4    2.1   16.6    6.0
    huggingface.co                         0.4    3.4   17.2    9.3
    github.com                             0.3    3.5   16.3   10.3
    s3.ap-northeast-1.amazonaws.com        0.6    3.0   16.4    7.9
    storage.googleapis.com                 0.5    2.8   20.6   32.7
  ダウンロード PyTorch の wheel: 707 Mbps (84.3 MB/s、300 MB を 3.56 秒)
  ダウンロード Hugging Face のモデル: 192 Mbps (22.9 MB/s、300 MB を 13.13 秒)
  アップロード Cloudflare: 636 Mbps (75.8 MB/s、25 MB を 0.33 秒)
```

## 転送速度と GPU を詳しく測る

`bench.py` の転送速度は接続 1 本、1 回だけの計測です。回線の太さを比べたいときは `net_bench.py` を使います。PyTorch、Hugging Face、PyPI からのダウンロードを接続 1 本と 8 本で 8 秒ずつ、Cloudflare へのアップロードを 1 本 (100 MB) と 8 本 (50 MB ずつ) で測り、全体を 3 回繰り返します (4 分ほど)。こちらも標準ライブラリだけで動きます。

```bash
ssh ubuntu@<VM> python3 - < net_bench.py > net.json
```

GPU は `gpu_bench.py` で測ります。torch と torchvision が必要なので、VM に入っていなければ先に入れてください。GPU の種類やドライバなどのメタ情報と、行列積、ResNet-50、Transformer、メモリコピーの速度を、GPU 1 枚ずつ順に測ります (1 枚あたり 1 分半ほど)。

```bash
ssh ubuntu@<VM> <torch の入った python> - < gpu_bench.py > gpu.json
```

## 結果を保存する

`save_result.py` は、上の 3 つの JSON を 1 つにまとめて `results/v1/yyyy-mm-dd-hh-mm-<名前>.json` に保存します。`results/` は `.gitignore` に入っています。

JSON の形式は [`benchmark-result-schema/v1.json`](benchmark-result-schema/v1.json) にあります。スキーマはバージョンごとにファイルを分けていて、結果も同じバージョンのディレクトリ (`results/v1/`) に入ります。形式を変えるときは `v2.json` を足し、`v1.json` は残します。

```bash
python3 save_result.py my-vm --bench bench.json --net net.json --gpu gpu.json --note "東京、GPU 2 枚"
```

## 結果を読むときの注意

- 起動にかかった時間は `systemd-analyze` の値で、OS が起動を始めてから終えるまでの時間です。VM の作成を頼んでから ssh でつながるまでの時間は含みません。
- steal は、CPU の計測全体の間に、ハイパーバイザーが他の VM に CPU を回した時間の割合です。0% に近ければ、コアを他の VM と取り合っていません。
- ディスクの計測は、対象のディレクトリに 1 GB のファイルを作り、終わったら消します。空きが 2 GB 以上必要です。
- メモリの帯域は、同じホストに載っている他の VM の影響を受けます。数分のうちに 2 倍近く変わることがあるので、比べるときは何度か実行してください。
- メモリの値は 1 秒あたりに処理したバッファの大きさです。コピーは読みと書きの両方が起きるので、メモリを流れるデータはその 2 倍になります。
- キャッシュ経由の連続書き込みは、ホスト側が fsync をどう扱うかで大きく変わります。それ以外の連続読み書きとランダム読み書きは、OS のキャッシュを通さず (O_DIRECT) に測っています。ディスクの帯域を見るときは、ファイルを大きく (`--disk-mb 4096` など) すると安定します。ランダム書き込みは 1 回ごとにディスクに届くまで待つ (O_DSYNC) ので、データベースのコミットに近い条件です。
- ランダム読み書きは Python のスレッドで行っています。とても速いディスクでは、16 並列の IOPS は Python の処理速度で頭打ちになり、ディスクの上限より低く出ます。上限を正確に知りたいときは fio を使ってください。
- ダウンロードとアップロードは接続 1 本、1 回だけの計測です。値は実行のたびにかなり変わるので、比べるときは何度か実行してください。
- 8 本の接続で数 Gbps を超えると、`net_bench.py` は Python の処理速度で頭打ちになり、回線の上限より低く出ることがあります。
- コンテナ (Docker など) の中では、コア数とメモリはホスト全体の値が出ます。割り当ては cgroup から読んで別に表示し、全コアの計測は割り当てられたコア数のスレッドで行います。steal はホスト全体の値です。
- 計測先のホストと URL は `bench.py` の先頭にあります。自分が使うリージョンやサービスに書き換えて使えます。
