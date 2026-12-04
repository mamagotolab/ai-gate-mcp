# AI検問所MCP

社内の文書を外部AIに渡す前に、手元のPCで検査する確認補助ツールです。人が全文を見て Accept した内容だけを返します。番号や連絡先の一部を伏せられますが、人名・住所・病歴・機密の内容は残る可能性があります。

**最初に [検出の定義と限界](DEFINITIONS.md) を読んでください。** Accept は、本人の同意・社内承認・契約上の許可を代わりに満たすものではありません。承認した内容は接続先アプリへ返り、設定に従って外部AIへ送られる場合があります。

## 導入前に用意するもの

- Python 3.13以上と [uv](https://docs.astral.sh/uv/getting-started/installation/) が必要です。
- Claude Codeなど、MCPの確認フォーム（Elicitationのフォーム形式）に対応した接続先を使います。**導入前に、使う接続先が対応しているか確認してください。** 非対応の接続先では確認フォームが出ないため、使えません。
- 本物の顧客資料を使う前に、架空の文書で Accept・Decline・キャンセルを試します。
- 元資料は、AIの通常の作業フォルダとは別の専用フォルダへ置きます。
- 接続先AIの利用目的・保存・学習利用などの条件を確認します。

以下の `/opt/ai-gate-mcp` は、実際に配置したフォルダの絶対パスへ置き換えてください。

## Linux / WSL2

Ubuntu系の環境では、端末で次を実行します。WSLは WSL2 を使います。

```bash
sudo apt-get install bubblewrap socat
cd /opt/ai-gate-mcp
uv sync --locked
```

`config.toml` の `allowed_dirs` を元資料の専用フォルダへ変更します。

```toml
allowed_dirs = ["/srv/gate-inputs", "/opt/ai-gate-mcp/outputs/masked"]
confirm_when_clean = true
watch_terms = ["架空顧客", "架空案件"]
```

`read_document`・`profile_file`・`mask_file` は、許可フォルダの外のファイルを読みません。`run_script` も `inputs` の受付時に同じ制限を適用しますが、実行中の読み取り範囲は下記の隔離方式に従います。シンボリックリンクは、実際の保存先で判定します。登録語はその表記に一致した箇所だけを検出します。

Claude Codeへ登録します。

```bash
claude mcp add --transport stdio ai-gate -- uv run --project /opt/ai-gate-mcp python /opt/ai-gate-mcp/server.py
```

プロジェクトの `.mcp.json` に書く場合は、次の形です。JSON内のパスは絶対パスにします。

```json
{
  "mcpServers": {
    "ai-gate": {
      "command": "uv",
      "args": ["run", "--project", "/opt/ai-gate-mcp", "python", "/opt/ai-gate-mcp/server.py"]
    }
  }
}
```

登録方法の根拠：[Claude Code公式・MCP接続](https://code.claude.com/docs/en/mcp.md)。

`bwrap` が未導入の場合や、OSの制限で起動できない場合、スクリプトは実行しません。ネットワークの隔離が許可されているLinux / WSL2環境が必要です。起動失敗を通信遮断の成功とは扱いません。

## Windows

文書の確認・表の処理は Windows でも利用できます。通信を遮断したPython実行には追加設定が必要です。

1. プロジェクトのフォルダで `uv sync --locked` を実行します。
2. 通常用とは別に、専用Pythonを `C:\ai-gate-python\python.exe` などへ配置します。このPythonに一般の作業を兼用させないでください。

   uvで作る例です。インストーラーを使わず、Windowsの登録情報にも載せません。

   ```powershell
   uv python install 3.13 --install-dir C:\ai-gate-uv --no-bin --no-registry
   $src = (Get-ChildItem C:\ai-gate-uv -Directory -Filter 'cpython-3.13*')[0].FullName
   Move-Item $src C:\ai-gate-python
   Remove-Item C:\ai-gate-uv -Recurse -Force
   uv pip install --python C:\ai-gate-python\python.exe --break-system-packages openpyxl
   ```

   集計で使う部品は、次の手順で通信を遮断する前に入れてください。仮想環境（venv）の `python.exe` は本体を別に起動するため、遮断の対象には使わないでください。
3. `config.toml` に `windows_python = 'C:\ai-gate-python\python.exe'` と設定します。
4. 管理者のPowerShellで、次を1回実行します。全プロファイルのファイアウォールを有効にし、専用Pythonの外向き通信を遮断します。

```powershell
.\setup_windows_firewall.ps1 -PythonPath 'C:\ai-gate-python\python.exe'
```

Claude Codeへの登録例です。配置先を置き換えてください。

```powershell
claude mcp add --transport stdio ai-gate -- uv run --project C:\tools\ai-gate-mcp python C:\tools\ai-gate-mcp\server.py
```

このツールは、専用Pythonの遮断規則と全プロファイルの有効状態を毎回確認します。続けて、同じPythonで `1.1.1.1:443` への接続が失敗することを実測します。規則不足・確認失敗・接続成功の場合は実行しません。

**Windowsでは、コードが出力先の外へ書き込んだことを検知できません。** 監査フックは補助で、すり抜けの可能性があります。他の実行手段までファイアウォールで遮断するものではありません。扱う資料とコードを確認できる人だけが承認してください。

## Claude Codeの直接読み取りを制限する

「検問所を使って」と伝えるだけでは、他の読み取り経路は止まりません。Claude Codeの `.claude/settings.json` に、**ファイルツール用の拒否と、シェルのサンドボックス用の拒否を両方**設定します。既存設定へ項目を追加し、他の設定を消さないでください。

次はLinux / WSL2の例です。元資料と、このツールが保存する確認前のデータを直接読めないようにします。

```json
{
  "permissions": {
    "deny": [
      "Read(//srv/gate-inputs/**)",
      "Read(//opt/ai-gate-mcp/previews/**)",
      "Read(//opt/ai-gate-mcp/scripts/**)",
      "Read(//opt/ai-gate-mcp/outputs/**)",
      "Read(//opt/ai-gate-mcp/logs/**)"
    ]
  },
  "sandbox": {
    "enabled": true,
    "failIfUnavailable": true,
    "allowUnsandboxedCommands": false,
    "filesystem": {
      "denyRead": [
        "/srv/gate-inputs",
        "/opt/ai-gate-mcp/previews",
        "/opt/ai-gate-mcp/scripts",
        "/opt/ai-gate-mcp/outputs",
        "/opt/ai-gate-mcp/logs"
      ]
    }
  }
}
```

`Read(//...)` の `//` は、ルートからの絶対パスを表します。ファイルツールの拒否だけでは、任意のシェルプログラムによる読み取りまで防げません。`denyRead` はシェル側に適用されます。`failIfUnavailable: true` は、依存不足などでサンドボックスを起動できない場合に停止させます。MCPサーバーはシェルのサンドボックスの外で動くため、検問所自身は許可された元資料を読み取れます。

**Claude CodeのサンドボックスはWindowsネイティブでは動きません。Windowsでこの二重の制限を使うには、Claude CodeをWSL2内で動かしてください。** Windowsネイティブの専用Pythonの通信遮断とは、別の制限です。ほかのMCP・外部アプリ・手動の貼り付けは、この設定だけでは防げません。

設定後は架空のファイルで、Readとシェルの両方が直接読めないことを確認します。サンドボックス外の実行を許可しないでください。実際のパスに合わせて、保護するフォルダを漏れなく設定します。

根拠：[公式・権限設定](https://code.claude.com/docs/en/permissions.md)、[公式・サンドボックス](https://code.claude.com/docs/en/sandboxing.md)。

## 検問所自身の権限を絞る

検問所（このMCPサーバー）は、Claude Codeのシェル用サンドボックスの外で、起動した利用者と同じ権限で動きます。生の元資料を読むのは検問所自身です。そのため、検問所に与える範囲も最小にします。

- `allowed_dirs` は元資料の専用フォルダだけにします。ホームフォルダ全体などの広い場所を指定しないでください。
- 検問所は、`uv sync` で部品を入れたあとは通信を使いません。Linux / WSL2では、通信できない状態で起動できます。

```json
{
  "mcpServers": {
    "ai-gate": {
      "command": "bwrap",
      "args": ["--dev-bind", "/", "/", "--unshare-net", "--die-with-parent", "--",
               "/opt/ai-gate-mcp/.venv/bin/python", "/opt/ai-gate-mcp/server.py"]
    }
  }
}
```

この形では、検問所のプロセスは外部へ接続できません。`run_script` の隔離実行も、この中でそのまま動きます（2026-12-04、Arch Linuxで文書の読み取り・実行・結果確認を確認）。`uv run` は通信を試みる場合があるため、ここでは `.venv` のPythonを直接指定しています。ファイルの読み書きの範囲はこの形では絞りません。

Windowsでは、検問所のプロセスの通信を止める手順をまだ用意していません。`uv run` で使うPythonは他の用途と共用になる場合があり、ファイアウォールで止めると影響が広がるためです。

## 使い方

Claude Codeへ、次のように依頼します。表示された確認フォームでは、保存先のファイルを自分のエディターで開いて全文を確認してください。AIに開かせると、承認の前に内容が渡ってしまいます。

| やりたいこと | 依頼の例 | AIへ返るもの |
|---|---|---|
| 文書を確認して読む | 「`/srv/gate-inputs/連絡.txt` を `read_document` で読んで」 | 承認した形の抽出本文です。 |
| 大きな表の構成を見る | 「`profile_file` で `/srv/gate-inputs/一覧.csv` の構成を調べて」 | 承認後に、各シートの行数・列名・空でない件数・型の推定・検出件数・伏せ字済み先頭5行です。 |
| コピーを作る | 「`mask_file` で一覧を伏せ字にして。`mask_columns` は `["氏名", "住所"]`」 | 出力ファイルの絶対パス・行数・検出件数です。本文は返しません。 |
| 手元で集計する | 「Pythonを作り、`run_script` にコードと `inputs` を渡して。結果はまだ見せないで」 | 承認後の実行の成功／失敗と結果IDだけです。 |
| 実行結果を見る | 「その結果IDを `show_result` で確認して」 | 再承認した標準出力・標準エラー・終了コード・所要時間・時間切れの有無・ファイル名・サイズ・ファイル数です。 |

`profile_file` と `mask_file` はCSV / TSV / XLSXに対応します。行数は、見出しを除くデータ行の数です。Excelは全シートを扱います。シートの寸法が不明なファイルは走査量の上限を確認できないため拒否します。数式を再計算せず、保存済みの値を使います。列の検出件数は各セルの検出結果を足します。列名からの印や型は推定です。意味や正しさを保証しません。先頭5行以外の本文は構成確認では返しません。

`mask_columns` は列名の完全一致です。複数シートでは、同じ列名の列すべてが対象です。一つのシートにだけ存在する列も指定できます。どのシートにもない名前は、出力前にエラーにします。

コピーは `outputs/masked/` に保存します。ExcelはシートごとのCSVになります。出力名にはシート名を使わず、`sheet1`・`sheet2` のような番号を使います。入力は最初に一時コピーへ固定し、検証・指紋計算・伏せ字処理はそのコピーに対して行います。**伏せ字済みのコピーにも氏名・住所などは残る可能性があります。AIに中身を読ませるときは `read_document` を通してください。** 大きなコピーは通常の文書サイズ制限を超えるため、構成確認や手元での集計を使います。

### 集計コードの例

`run_script` のコードでは、`INPUTS` は確認時の入力コピーのパス一覧、`OUTPUT_DIR` は承認した出力先です。元ファイルの代わりに `INPUTS` を使ってください。Linux / WSL2では、入力は確認時のコピーフォルダ（`scripts/<id>.inputs`）だけを読み取り専用で公開します。元ファイルやその親フォルダは公開しません。Windowsでは読み取り範囲をOSで隔離していないため、承認した入力以外の資料を読むコードでないことも確認します。

```python
import csv
from pathlib import Path

with open(INPUTS[0], encoding="utf-8-sig", newline="") as f:
    件数 = sum(1 for _ in csv.DictReader(f))
Path(OUTPUT_DIR, "集計.csv").write_text(f"件数\n{件数}\n", encoding="utf-8-sig")
print(f"件数,{件数}")
```

フォームにはコードの保存場所・入力・出力先・隔離方式・照合番号を表示します。コードを開き、意図しない処理がないか確認します。拒否・キャンセルなら実行しません。同じコード・入力・設定の再送では、保存済みの実行結果を再利用します。

出力ファイル名・サイズ・ファイル数・終了コード・所要時間は、実行完了通知には含めません。`show_result` で標準出力・標準エラーと一緒に検出・フォーム確認を行い、承認した形だけをAIへ返します。ファイル名が伏せられた場合、表示名と実際の保存名は異なります。

Linux / WSL2は bubblewrap で通信・プロセスを隔離します。読み取れるのは `/usr`、存在する `/bin`・`/lib`・`/lib64`・`/sbin`（環境に合わせてリンクまたは読み取り専用）、Python本体（`sys.base_prefix`）と `.venv`、`runner.py`、保存したスクリプト1本、確認時の入力コピーフォルダです。`/etc` は存在する `localtime` と `ld.so.cache` だけを公開し、`/proc` と `/dev` は隔離環境用に用意します。ホストの `/` 全体・ツールフォルダ全体・元入力の親フォルダ・`/home` 全体・`/srv`・`/mnt` は公開しません。必要なパスの空の親ディレクトリだけが見える場合があります。`/tmp` と `/run` は一時領域で、出力先だけを永続的な書き込み先にします。一時領域への書き込みは残りません。Pythonの監査フックでも通信と別プログラムの起動を拒否しますが、これは補助です。

実行の前に、監査フックを付けない同じ隔離方式で通信を試します。接続が失敗した場合だけ実行を続けます。時間制限の既定は600秒です。標準出力・標準エラーはそれぞれ先頭200KiBまで保存し、残りは破棄します。実行中のディスク全体の使用量や計算負荷まで制限する仕組みではありません。

`show_result` は、保存済みの出力と実行情報を検出してから確認します。ファイル一覧は1000件まで、一覧を含む実行情報は200Ki文字までとし、超えた場合は返しません。小さい数字は少人数の集計かもしれないと注意を促します。数字の意味を判定するものではありません。作成したCSV等を読む場合は、別に `read_document` を通します。

## 設定と保存データ

| 設定 | 既定値・意味 |
|---|---|
| `max_bytes` | 5,000,000。通常の文書読み取りの上限バイト数です。 |
| `profile_max_bytes` | 2,147,483,648。表の構成確認・コピー作成の上限バイト数です。Excelは別途、全シートの寸法の積の合計を空セル込みで2,000,000セルまでに制限します。CSV / TSVは1セル10,000,000文字までです。 |
| `run_timeout_sec` | 600。スクリプト実行の制限時間です。 |
| `windows_python` | 空。Windows専用Pythonを設定するまで実行しません。 |
| `small_count_threshold` | 3。この数未満の小さい数字に注意を促します。 |
| `output_dir` | 空なら、このツールのフォルダの `outputs/` です。相対パスもツールのフォルダから解決します。 |

`logs/検問ログ.csv` は、日時・OSユーザー・パス・照合番号・ルール版・種類別件数・判断・接続方式・ツール名を記録します。検出値やコード本文は記録しません。ただし、ユーザー名やパスに個人名・顧客名が含まれる場合があります。

`previews/` は確認用の全文です。次の書き出し時に24時間超のファイルを削除します。検出なしの全文には、生の情報が含まれる場合があります。`scripts/` にはコードと確認時の入力コピーが残ります。`outputs/runs/` には実行結果と標準出力・標準エラーが残ります。これらとログは、自動削除しません。

共有せず、閲覧権限・保存期間・削除する担当者を決めてください。処理中は削除しないでください。不要になった実行結果は対応するフォルダごと削除できます。`.gitignore` はGitへの追加を避ける設定であり、アクセス制限ではありません。

## 開発時の確認

```bash
uv run pytest -q tests/
```

10万行のCSVを含む全体検証には、Linuxで次を使います。

```bash
systemd-run --user --scope -p MemoryMax=4G uv run pytest -q tests/
```

Windowsの規則確認は、Linux上でPowerShell呼び出しを差し替えてテストします。Linuxの実隔離テストは、起動できる環境では通信失敗・原本への書き込み拒否・時間切れを検証します。隔離が起動できない制限環境では、処理を拒否して結果を作らないことを検証します。これは、その環境で実隔離に成功したという意味ではありません。追加の最小構成テストではopenpyxl・CSVと、標準ライブラリによる列選択・型変換・グループ集計・保存、許可外ファイルの非公開と読み取り専用を確認します。このテストはbwrapが利用できない場合に理由付きでスキップします。
