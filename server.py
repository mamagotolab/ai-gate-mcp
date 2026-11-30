"""AI検問所MCP（試作）

AIに文書を渡す前に、PCの中だけで個人情報・機密情報を検査する。
人がフォームで「伏せ字にして渡す／そのまま渡す／渡さない」を選び、選ばれた形の文書だけをAIに返す。
判断はログに残す（値そのものは残さない）。
"""

from __future__ import annotations

import csv
import getpass
import hashlib
import io
import json
import os
import re
import platform
import shutil
import signal
import subprocess
import sys
import threading
import tempfile
import time
from contextlib import contextmanager
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from detect import CONFIDENTIAL, RULES_VERSION, Finding, detect, load_config, mask, normalize, preview
from mcp.server.mcpserver import (
    AcceptedElicitation,
    Context,
    Elicit,
    ElicitationResult,
    MCPServer,
    Resolve,
)

ROOT = Path(__file__).parent
LOG = ROOT / "logs" / "検問ログ.csv"
MAX_PREVIEW = 8
CSV_FIELD_LIMIT = 10_000_000
csv.field_size_limit(CSV_FIELD_LIMIT)
MAX_CELLS = 2_000_000  # Excelで走査するセル数の上限（空のセルも数える）
_LOG_LOCK = threading.Lock()
MASK, AS_IS, BLOCK = "伏せ字にして渡す", "そのまま渡す", "渡さない"

mcp = MCPServer("ai-gate")


class MaskChoice(BaseModel):
    """番号・連絡先が見つかった文書：渡し方だけ選ぶ。渡すかどうかは Accept／Decline で決める。"""
    how: Literal["伏せ字にして渡す", "そのまま渡す"] = Field(default=MASK, title="渡し方")


class NoChoice(BaseModel):
    """選ぶ項目なし。Accept＝そのまま渡す、Decline＝渡さない。"""


BUTTONS = "\n【Accept＝AIに渡す／Decline＝渡さない】"



class _Auto(BaseModel):
    """人に聞かずに決めた結果（読めない・検出なしで確認しない設定）。"""
    decision: str


class GateError(Exception):
    """AIに返してよい短い理由だけを持つ例外。"""


@dataclass
class Scan:
    path: Path
    original: str  # 抽出したままの本文（「そのまま渡す」で返す）
    text: str      # 全角→半角に揃えた本文（検出と伏せ字はこちら）
    findings: list[Finding]
    digest: str  # 確認した中身の指紋。中身が変わると別の質問になり、聞き直しになる
    counts: Counter | None = None


def _allowed(p: Path, config: dict) -> bool:
    dirs = [Path(d).expanduser().resolve() for d in config.get("allowed_dirs", [])]
    return any(p.is_relative_to(d) for d in dirs)


def _decode(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    for enc in ("utf-8-sig", "cp932"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise GateError("文字コードを判別できないため読みませんでした。")


def _excel_value(cell) -> str:
    v = cell.value
    if v is None:
        return ""
    fmt = cell.number_format or ""
    if isinstance(v, int) and re.fullmatch(r"[0-]+", fmt) and "0" in fmt:
        # 表示形式「0000000」「000-0000-0000」で消えた先頭ゼロとハイフンを戻す
        digits = iter(str(v).zfill(fmt.count("0")))
        return "".join(next(digits) if ch == "0" else ch for ch in fmt) + "".join(digits)
    return str(v)


def extract_text(path: Path, raw: bytes) -> str:
    suffix = path.suffix.lower()
    if suffix == ".docx":
        import docx

        d = docx.Document(io.BytesIO(raw))
        parts: list[str] = []

        def add_block(container) -> None:
            parts.extend(p.text for p in container.paragraphs)
            for table in container.tables:
                for row in table.rows:
                    parts.append("\t".join(c.text for c in row.cells))

        for sec in d.sections:  # ヘッダー・フッターも読む
            for hf in (sec.header, sec.first_page_header, sec.even_page_header,
                       sec.footer, sec.first_page_footer, sec.even_page_footer):
                if not hf.is_linked_to_previous:
                    add_block(hf)
        add_block(d)
        return "\n".join(parts)
    if suffix in (".xlsx", ".xlsm"):
        import openpyxl

        wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True)
        if sum(ws.max_row * ws.max_column for ws in wb.worksheets) > MAX_CELLS:
            raise GateError("表の範囲が広すぎるため読みませんでした。")
        parts = []
        for ws in wb.worksheets:
            parts.append(f"# シート: {ws.title}")
            for row in ws.iter_rows():
                vals = [_excel_value(c) for c in row]
                if any(vals):
                    parts.append("\t".join(vals))
                for c in row:
                    if c.comment:
                        parts.append(f"（コメント {c.coordinate}）{c.comment.text}")
        return "\n".join(parts)
    if suffix in (".txt", ".md", ".csv", ".tsv", ".json", ".log"):
        return _decode(raw)
    raise GateError(f"この形式はまだ扱えません：{suffix}")


def _scan(path: str) -> Scan:
    config = load_config()
    p = Path(path).expanduser().resolve()  # シンボリックリンクや .. を解決してから判定
    if not _allowed(p, config):
        raise GateError("許可されたフォルダの外なので読みませんでした。")
    if not p.is_file():
        raise GateError("ファイルが見つかりませんでした。")
    if p.stat().st_size > int(config.get("max_bytes", 5_000_000)):
        raise GateError("ファイルが大きすぎるため読みませんでした。")
    raw = p.read_bytes()
    try:
        original = extract_text(p, raw)
    except GateError:
        raise
    except Exception:
        raise GateError("ファイルを読み取れませんでした（壊れているか、対応していない作りです）。") from None
    text = normalize(original)
    findings = detect(text, config)
    digest = hashlib.sha256(raw + RULES_VERSION.encode() + repr(sorted(config.items())).encode()).hexdigest()[:12]
    return Scan(p, original, text, findings, digest)


def _summary(findings: list[Finding]) -> str:
    counts = Counter(f.kind for f in findings)
    lines = ["・" + "、".join(f"{k} {n}件" for k, n in counts.items())]
    for f in findings[:MAX_PREVIEW]:
        lines.append(f"　{f.kind}：{preview(f)}")
    if len(findings) > MAX_PREVIEW:
        lines.append(f"　ほか {len(findings) - MAX_PREVIEW}件")
    return "\n".join(lines)


@dataclass
class Scanned:
    scan: Scan | None
    error: str = ""


def scan_doc(path: str) -> Scanned:
    """1回の呼び出しで1度だけ読む。フォームと本体はこの同じ読み取り結果を使う
    （確認後にファイルが差し替わっても、人が確認した中身だけを返す）。"""
    try:
        return Scanned(_scan(path))
    except GateError as e:
        return Scanned(None, str(e))


def ask_decision(scanned: Annotated[Scanned, Resolve(scan_doc)]):
    scan = scanned.scan
    if scan is None:
        return _Auto(decision=BLOCK)  # 読めない理由は本体で返す
    preview_path = _write_preview(scan.path.name, scan.digest, mask(scan.text, scan.findings))
    head = (f"『{scan.path.name}』をAIに渡す前に確認してください。\n"
            f"伏せ字後の全文はここで確認できます：{preview_path}\n"
            "伏せ字なしで渡す場合は元のファイルを開いて確認してください。\n")
    # 照合番号：確認した中身の指紋。確認の途中でファイルが差し替わると番号が変わり、質問が変わるので聞き直しになる
    tail = f"\n（照合番号 {scan.digest[:8]}：確認中にファイルが変わったら聞き直すための番号です）"
    if not scan.findings:
        if not load_config().get("confirm_when_clean", True):
            return _Auto(decision=AS_IS)
        return Elicit(head + "・ルールで見つかったものはありません（人名・住所・数字以外の機密は検出できません）" + BUTTONS + tail,
                      NoChoice)
    if any(f.kind == CONFIDENTIAL for f in scan.findings):
        return Elicit(head + "・機密の表示があります。伏せ字では本文の機密は守れないため、伏せ字なしで渡すか、渡さないかの二択です。\n"
                      + _summary(scan.findings) + BUTTONS + tail, NoChoice)
    return Elicit(head + _summary(scan.findings) + BUTTONS + tail, MaskChoice)


def _write_preview(name: str, digest: str, text: str) -> Path:
    folder = ROOT / "previews"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    for p in folder.iterdir():
        if p.is_file() and p.stat().st_mtime < time.time() - 86400:
            p.unlink(missing_ok=True)
    p = folder / f"{_safe_name(name)}.{digest}.伏せ字.txt"
    _private_write(p, text)
    return p.resolve()


def _private_write(path: Path, text: str) -> None:
    # 実行コードが置いたリンクをたどらず、新しいファイルへ置き換える。
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
            temporary = Path(f.name)
            f.write(text)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _safe_name(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .") or "ファイル"


def _log(scan: Scan | None, path: str, decision: str, protocol: str = "", tool: str = "read_document") -> None:
    with _LOG_LOCK:
        _write_log(scan, path, decision, protocol, tool)


def _write_log(scan: Scan | None, path: str, decision: str, protocol: str, tool: str) -> None:
    LOG.parent.mkdir(exist_ok=True)
    new_file = not LOG.exists()
    if not new_file:
        # 旧形式のログは値を変更せず、ツール名の列だけ補う。
        with LOG.open(newline="", encoding="utf-8-sig") as f:
            header = next(csv.reader(f), [])
        if "ツール名" not in header:
            temporary = LOG.with_suffix(".移行中.csv")
            with LOG.open(newline="", encoding="utf-8-sig") as src, temporary.open("w", newline="", encoding="utf-8-sig") as dst:
                rows, writer = csv.reader(src), csv.writer(dst)
                writer.writerow(next(rows) + ["ツール名"])
                for row in rows:
                    writer.writerow(row + ["read_document"])
            temporary.replace(LOG)
    with LOG.open("a", newline="", encoding="utf-8-sig" if new_file else "utf-8") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["日時", "OSユーザー", "ファイル", "文書ID", "ルール版", "見つかったもの", "判断", "接続方式", "ツール名"])
        counts = (scan.counts if scan.counts is not None else Counter(x.kind for x in scan.findings)) if scan else Counter()
        w.writerow([
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            getpass.getuser(),
            str(scan.path) if scan else path,
            scan.digest if scan else "",
            RULES_VERSION,
            "、".join(f"{k}{n}" for k, n in counts.items()) or "なし",
            decision,
            protocol,
            tool,
        ])


@mcp.tool()
def read_document(
    path: str,
    ctx: Context,
    scanned: Annotated[Scanned, Resolve(scan_doc)],
    choice: Annotated[ElicitationResult[BaseModel], Resolve(ask_decision)],
) -> str:
    """社内文書を読むときは必ずこのツールを使う。個人情報・機密情報を先に検査し、
    人が許可した形（伏せ字など）の本文だけを返す。対応形式：txt, md, csv, json, docx, xlsx。"""
    protocol = ctx.protocol_version or ""
    scan = scanned.scan
    if scan is None:
        _log(None, path, f"読まなかった：{scanned.error}", protocol)
        return scanned.error

    if not isinstance(choice, AcceptedElicitation):
        decision = BLOCK  # Decline・閉じた・キャンセルした場合は渡さない
    elif isinstance(choice.data, _Auto):
        decision = choice.data.decision
    elif isinstance(choice.data, MaskChoice):
        decision = choice.data.how
    else:
        decision = AS_IS  # 選ぶ項目のないフォームで Accept
    _log(scan, path, decision, protocol)

    if decision == BLOCK:
        return "確認者の判断でAIに渡していません。中身については答えられません。"
    if decision == MASK:
        return ("（本文。ルールで見つけた番号・連絡先などを［種類］に置き換え済み。"
                "人名・住所などは残っている可能性がある）\n\n" + mask(scan.text, scan.findings))
    if isinstance(choice.data, _Auto):
        note = "（設定により確認を省略して返却）"
    else:
        note = "（確認者が伏せ字なしで渡すことを許可）" if scan.findings else "（確認者が許可）"
    return f"{note}\n\n{scan.original}"




# 表は全件をメモリに載せず、同じファイル記述子から逐次読み取る。
def _table_path(path: str) -> tuple[Path, dict]:
    config = load_config()
    p = Path(path).expanduser().resolve()
    if not _allowed(p, config):
        raise GateError("許可されたフォルダの外なので読みませんでした。")
    if not p.is_file():
        raise GateError("ファイルが見つかりませんでした。")
    if p.suffix.lower() not in (".csv", ".tsv", ".xlsx"):
        raise GateError("表の対応形式は csv / tsv / xlsx です。")
    if p.stat().st_size > int(config.get("profile_max_bytes", 2 * 1024**3)):
        raise GateError("ファイルのサイズが大きすぎるため読みませんでした。")
    return p, config


@contextmanager
def _tables(p: Path):
    if p.suffix.lower() == ".xlsx":
        import openpyxl
        with p.open("rb") as raw:
            wb = openpyxl.load_workbook(raw, read_only=True, data_only=True)
            try:
                if any(ws.max_row is None or ws.max_column is None for ws in wb.worksheets):
                    raise GateError("シートの寸法が不明なため、走査量の上限を確認できませんでした。")
                if sum(ws.max_row * ws.max_column for ws in wb.worksheets) > MAX_CELLS:
                    raise GateError("表の範囲が広すぎるため読みませんでした。")
                yield ((ws.title, ([_excel_value(c) for c in row] for row in ws.iter_rows()))
                       for ws in wb.worksheets)
            finally:
                wb.close()
        return
    with p.open("rb") as raw:
        bom = raw.read(2)
        raw.seek(0)
        if bom in (b"\xff\xfe", b"\xfe\xff"):
            encoding = "utf-16"
        else:
            import codecs
            decoder = codecs.getincrementaldecoder("utf-8-sig")()
            encoding = "utf-8-sig"
            try:
                while block := raw.read(65536):
                    decoder.decode(block)
                decoder.decode(b"", final=True)
            except UnicodeDecodeError:
                encoding = "cp932"
            raw.seek(0)
        with io.TextIOWrapper(raw, encoding=encoding, newline="") as text:
            try:
                yield [(p.stem, csv.reader(text, delimiter="\t" if p.suffix.lower() == ".tsv" else ","))]
            except csv.Error as e:
                if "field larger than field limit" in str(e):
                    raise GateError(f"CSVの1セルが上限（{CSV_FIELD_LIMIT}文字）を超えています。") from None
                raise


def _fingerprint(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _output_root(config: dict) -> Path:
    p = Path(config.get("output_dir") or ROOT / "outputs").expanduser()
    return (ROOT / p).resolve() if not p.is_absolute() else p.resolve()


def _data_type(value: str) -> str:
    if re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", value):
        return "数値"
    if re.fullmatch(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[ T].*)?", value):
        return "日付"
    return "文字"


def _table_summary(p: Path, config: dict) -> dict:
    def safe(value):
        text = normalize(value)
        return mask(text, detect(text, config))

    sheets = []
    with _tables(p) as tables:
        for title, rows in tables:
            header = next(rows, [])
            columns = []
            samples = []
            count = 0
            for row in rows:
                count += 1
                # 見出しより長い行も切り捨てず、無名の列として扱う。
                while len(columns) < max(len(header), len(row)):
                    i = len(columns)
                    name = header[i] if i < len(header) else f"列{i + 1}（見出しなし）"
                    columns.append({"列名": safe(name), "空でない件数": 0, "型の推定": "空欄",
                                    "検出件数": Counter(), "個人情報らしい列": bool(re.search(
                                        r"氏名|名前|住所|電話|メール|生年月日|誕生日|年齢|性別|口座|カード|name|address|phone|mail|birth|age|gender|account|card", name, re.I))})
                masked_row = []
                for i, value in enumerate(row):
                    normalized = normalize(value)
                    findings = detect(normalized, config)
                    column = columns[i]
                    if value.strip():
                        column["空でない件数"] += 1
                        kind = _data_type(value.strip())
                        old = column["型の推定"]
                        column["型の推定"] = kind if old in ("空欄", kind) else "文字"
                    column["検出件数"].update(f.kind for f in findings)
                    if len(samples) < 5:
                        masked_row.append(mask(normalized, findings))
                if len(samples) < 5:
                    samples.append(masked_row)
            if not columns:
                columns = [{"列名": safe(name), "空でない件数": 0, "型の推定": "空欄", "検出件数": {},
                            "個人情報らしい列": bool(re.search(r"氏名|名前|住所|電話|メール|生年月日|誕生日|年齢|性別|口座|カード", name))}
                           for name in header]
            sheets.append({"シート名": safe(title), "行数": count, "列": columns, "先頭5行": samples})
    return {"シート": sheets}


@dataclass
class Profiled:
    scan: Scan | None
    error: str = ""


def prepare_profile(path: str) -> Profiled:
    try:
        p, config = _table_path(path)
        data = _table_summary(p, config)
        original = json.dumps(data, ensure_ascii=False, indent=2)
        text = original  # 各セル・列名・シート名は伏せ字済み。置換記号を再正規化しない。
        digest = hashlib.sha256((original + RULES_VERSION + repr(sorted(config.items()))).encode()).hexdigest()[:12]
        counts = Counter()
        for sheet in data["シート"]:
            for column in sheet["列"]:
                counts.update(column["検出件数"])
        return Profiled(Scan(p, original, text, [], digest, counts))
    except GateError as e:
        return Profiled(None, str(e))
    except (OSError, ValueError, UnicodeError, csv.Error):
        return Profiled(None, "表を読み取れませんでした。許可フォルダ、サイズ、形式、文字コードを確認してください。")
    except Exception:
        return Profiled(None, "表を読み取れませんでした。ファイルが壊れている可能性があります。")


def ask_profile(profiled: Annotated[Profiled, Resolve(prepare_profile)]):
    scan = profiled.scan
    if scan is None:
        return _Auto(decision=BLOCK)
    p = _write_preview(scan.path.name, scan.digest, mask(scan.text, scan.findings))
    return Elicit(f"表の構成をAIに渡します。列名そのものも返す内容に含まれます。\n"
                  f"伏せ字後の全文はここで確認できます：{p}\n"
                  f"{BUTTONS}\n（照合番号 {scan.digest}）", NoChoice)


@mcp.tool()
def profile_file(path: str, ctx: Context,
                 profiled: Annotated[Profiled, Resolve(prepare_profile)],
                 choice: Annotated[ElicitationResult[BaseModel], Resolve(ask_profile)]) -> str:
    """CSV・TSV・Excelを1行ずつ調べ、行数・列名・型・検出件数・伏せ字済み先頭5行を人の確認後に返します。"""
    scan = profiled.scan
    accepted = isinstance(choice, AcceptedElicitation) and not isinstance(choice.data, _Auto)
    _log(scan, path, AS_IS if accepted else BLOCK, ctx.protocol_version or "", "profile_file")
    if scan is None:
        return profiled.error
    if not accepted:
        return "確認者の判断でAIに渡していません。"
    return mask(scan.text, scan.findings)


@mcp.tool()
def mask_file(path: str, mask_columns: list[str] = []) -> str:
    """表を逐次読み取り、伏せ字済みのコピーを作ります。指定列はセル全体を伏せます。
    コピーにも氏名・住所などは残る可能性があります。AIに中身を読ませるときは read_document を通してください。"""
    created = []
    temporary = None
    try:
        p, config = _table_path(path)
        with tempfile.TemporaryDirectory(prefix="ai-gate-mask-") as staging:
            snapshot = Path(staging) / ("input" + p.suffix.lower())
            shutil.copyfile(p, snapshot)
            snapshot.chmod(0o600)
            if snapshot.stat().st_size > int(config.get("profile_max_bytes", 2 * 1024**3)):
                raise GateError("ファイルのサイズが大きすぎるため読みませんでした。")
            # 列の検証を終えてから出力する。行データは保持しない。
            headers = []
            with _tables(snapshot) as tables:
                for title, rows in tables:
                    headers.append((title, next(rows, [])))
            known = {name for _, names in headers for name in names}
            if any(c not in known for c in mask_columns):
                raise GateError("指定された列が見つかりませんでした。列名を確認してください。")
            digest = hashlib.sha256((_fingerprint(snapshot) + repr(mask_columns) + RULES_VERSION + repr(sorted(config.items()))).encode()).hexdigest()[:12]
            folder = _output_root(config) / "masked"
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            counts, total = Counter(), 0
            with _tables(snapshot) as tables:
                for sheet_index, (title, rows) in enumerate(tables, start=1):
                    header = next(rows, [])
                    suffix = f".sheet{sheet_index}" if p.suffix.lower() == ".xlsx" else ""
                    out = folder / f"{_safe_name(p.name)}.{digest}{suffix}.masked.csv"
                    # 同じフォルダの一時ファイルへ保存し、既存リンクをたどらず置換する。
                    with tempfile.NamedTemporaryFile(mode="w", newline="", encoding="utf-8-sig",
                                                     dir=folder, delete=False) as f:
                        temporary = Path(f.name)
                        writer = csv.writer(f)
                        writer.writerow([mask(normalize(v), detect(normalize(v), config)) for v in header])
                        for row in rows:
                            values = []
                            for i, value in enumerate(row):
                                text = normalize(value)
                                findings = detect(text, config)
                                counts.update(x.kind for x in findings)
                                values.append("［伏せた列］" if i < len(header) and header[i] in mask_columns else mask(text, findings))
                            writer.writerow(values)
                            total += 1
                    os.replace(temporary, out)
                    temporary = None
                    created.append(out)
            scan = Scan(p, "", "", [], digest, counts)
            _log(scan, path, "コピー作成", tool="mask_file")
            return json.dumps({"出力ファイル": [str(x.resolve()) for x in created], "行数": total, "検出件数": counts}, ensure_ascii=False)
    except Exception as e:
        for out in created:
            out.unlink(missing_ok=True)
        message = str(e) if isinstance(e, GateError) else "表のコピーを作れませんでした。形式と保存先を確認してください。"
        _log(None, path, "作成しなかった", tool="mask_file")
        return message
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@dataclass
class PreparedRun:
    script: Path | None = None
    inputs: tuple[Path, ...] = ()
    copies: tuple[Path, ...] = ()
    output: Path | None = None
    digest: str = ""
    error: str = ""


def prepare_run(code: str, inputs: list[str]) -> PreparedRun:
    try:
        config = load_config()
        paths = tuple(Path(x).expanduser().resolve() for x in inputs)
        for p in paths:
            if not _allowed(p, config):
                raise GateError("許可されたフォルダの外の入力は使えません。")
            if not p.is_file():
                raise GateError("入力ファイルが見つかりませんでした。")
        try:
            compile(code, "確認するコード", "exec")
        except (SyntaxError, ValueError):
            raise GateError("Pythonの文法に誤りがあるため実行しません。") from None
        # 確認後に元ファイルが変わっても、実行するのは確認時のコピー。
        hashes = [_fingerprint(p) for p in paths]
        digest = hashlib.sha256((code + repr(list(zip(map(str, paths), hashes))) + RULES_VERSION
                                 + repr(sorted(config.items()))).encode()).hexdigest()[:12]
        folder = ROOT / "scripts"
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        # 再質問でも保存先を変えず、同じコード・入力に対する承認を対応付ける。
        existing = sorted(folder.glob(f"*_{digest}.py"))
        script = existing[0] if existing else folder / f"{datetime.now():%Y%m%dT%H%M%S%f}_{digest}.py"
        script.write_text(code, encoding="utf-8")
        script.chmod(0o600)
        snapshots = folder / (script.stem + ".inputs")
        snapshots.mkdir(exist_ok=True, mode=0o700)
        copies = []
        for i, p in enumerate(paths):
            copy = snapshots / f"{i}_{_safe_name(p.name)}"
            shutil.copyfile(p, copy)
            copy.chmod(0o600)
            if _fingerprint(copy) != hashes[i]:
                raise GateError("入力が読み取り中に変更されたため実行しません。もう一度呼び出してください。")
            copies.append(copy.resolve())
        output = _output_root(config) / "runs" / script.stem
        return PreparedRun(script.resolve(), paths, tuple(copies), output, digest)
    except GateError as e:
        return PreparedRun(error=str(e))
    except Exception:
        return PreparedRun(error="入力やコードを保存できなかったため実行しません。")


def ask_run(prepared: Annotated[PreparedRun, Resolve(prepare_run)]):
    if prepared.error:
        return _Auto(decision=BLOCK)
    isolation = "bubblewrap（通信・プロセスの隔離、出力先以外は読み取り専用）" if platform.system() == "Linux" else "専用PythonとWindowsファイアウォール（出力先の外への書き込みは検知できません）"
    return Elicit(f"手元でPythonを実行します。コードを開いて確認してください。\n"
                  f"保存場所：{prepared.script}\n入力ファイル：{json.dumps(list(map(str, prepared.inputs)), ensure_ascii=False)}\n"
                  f"入力の確認時コピー：{json.dumps(list(map(str, prepared.copies)), ensure_ascii=False)}\n"
                  f"出力先：{prepared.output}\n隔離の方式：{isolation}\n"
                  "コードには INPUTS（入力コピーの絶対パス一覧）と OUTPUT_DIR（出力先）が渡されます。\n"
                  f"Accept＝実行／Decline＝実行しない\n（照合番号 {prepared.digest}）", NoChoice)


def _windows_python(config: dict) -> Path:
    configured = config.get("windows_python", "")
    if not configured:
        raise GateError("専用のWindows Pythonが設定されていないため実行しません。")
    python = Path(configured).expanduser().resolve()
    if not python.is_file():
        raise GateError("専用のWindows Pythonが見つからないため実行しません。")
    command = """$ErrorActionPreference = 'Stop'
$profiles = @(Get-NetFirewallProfile -PolicyStore ActiveStore | ForEach-Object { [pscustomobject]@{Name = [string]$_.Name; Enabled = [string]$_.Enabled} })
$rules = @(Get-NetFirewallRule -PolicyStore ActiveStore -Enabled True -Direction Outbound -Action Block | ForEach-Object {
    $r = $_
    $app = $r | Get-NetFirewallApplicationFilter
    $addr = $r | Get-NetFirewallAddressFilter
    $port = $r | Get-NetFirewallPortFilter
    $service = $r | Get-NetFirewallServiceFilter
    $interface = $r | Get-NetFirewallInterfaceFilter
    $type = $r | Get-NetFirewallInterfaceTypeFilter
    $security = $r | Get-NetFirewallSecurityFilter
    [pscustomobject]@{
        Enabled = [string]$r.Enabled; Direction = [string]$r.Direction; Action = [string]$r.Action
        Profile = [string]$r.Profile; Program = $app.Program; Package = $app.Package
        Service = $service.Service; InterfaceType = [string]$type.InterfaceType
        InterfaceAlias = @($interface.InterfaceAlias)
        LocalAddress = @($addr.LocalAddress); RemoteAddress = @($addr.RemoteAddress)
        Protocol = [string]$port.Protocol; LocalPort = @($port.LocalPort); RemotePort = @($port.RemotePort)
        IcmpType = @($port.IcmpType)
        LocalUser = $security.LocalUser; RemoteUser = $security.RemoteUser; RemoteMachine = $security.RemoteMachine
    }
})
[pscustomobject]@{Profiles = $profiles; Rules = $rules} | ConvertTo-Json -Depth 6 -Compress
"""
    try:
        r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                           capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        raise GateError("Windowsのファイアウォール設定を確認できないため実行しません。") from None
    try:
        valid = r.returncode == 0 and _windows_firewall_valid(json.loads(r.stdout), str(python))
    except (ValueError, TypeError, AttributeError):
        valid = False
    if not valid:
        raise GateError("専用Pythonの外向き遮断規則、または全プロファイルのファイアウォールが有効でないため実行しません。")
    return python


def _windows_firewall_valid(data: dict, python: str) -> bool:
    def any_value(value):
        return value == "Any" or value == ["Any"]

    profiles = data.get("Profiles", [])
    if (not isinstance(profiles, list) or len(profiles) != 3
            or {p.get("Name") for p in profiles} != {"Domain", "Private", "Public"}
            or any(str(p.get("Enabled")).lower() != "true" for p in profiles)):
        return False
    rules = data.get("Rules", [])
    if not isinstance(rules, list):
        return False
    unrestricted = ("Profile", "Package", "Service", "InterfaceType", "InterfaceAlias",
                    "LocalAddress", "RemoteAddress", "Protocol", "LocalPort", "RemotePort",
                    "IcmpType", "LocalUser", "RemoteUser", "RemoteMachine")
    return any(isinstance(r, dict) and str(r.get("Enabled")).lower() == "true"
               and r.get("Direction") == "Outbound" and r.get("Action") == "Block"
               and isinstance(r.get("Program"), str) and r["Program"].casefold() == python.casefold()
               and all(any_value(r.get(key)) for key in unrestricted) for r in rules)


def _linux_command(prepared: PreparedRun, payload: list[str]) -> list[str]:
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise GateError("bubblewrap（bwrap）がないため実行しません。")
    command = [bwrap, "--unshare-net", "--unshare-pid", "--die-with-parent",
               "--ro-bind", "/usr", "/usr", "--tmpfs", "/tmp", "--tmpfs", "/run",
               "--proc", "/proc", "--dev", "/dev"]
    for name in ("bin", "lib", "lib64", "sbin"):
        path = Path("/") / name
        if path.is_symlink():
            command += ["--symlink", os.readlink(path), str(path)]
        elif path.exists():
            command += ["--ro-bind", str(path), str(path)]
    # 必要な実行環境と承認時のコピーだけを公開する。親ディレクトリは公開しない。
    restore = {Path(sys.base_prefix).resolve(), Path(sys.prefix).absolute(),
               Path(__file__).parent.resolve() / "runner.py", prepared.script,
               prepared.script.with_suffix(".inputs")}
    for p in sorted(restore, key=lambda x: (len(x.parts), str(x))):
        command += ["--ro-bind", str(p), str(p)]
    for name in ("/etc/localtime", "/etc/ld.so.cache"):
        command += ["--ro-bind-try", name, name]
    command += ["--bind", str(prepared.output), str(prepared.output),
                "--chdir", str(prepared.output), "--", sys.executable, *payload]
    return command


def _sandbox_command(prepared: PreparedRun, payload: list[str]) -> list[str]:
    system = platform.system()
    if system == "Linux":
        return _linux_command(prepared, payload)
    if system == "Windows":
        return [str(_windows_python(load_config())), *payload]
    raise GateError("このOSでは隔離実行に対応していないため実行しません。")


def _capture_process(command: list[str], output: Path, timeout: float, env: dict | None = None) -> dict:
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    started = time.monotonic()
    destinations = []
    try:
        for name in ("stdout.txt", "stderr.txt"):
            path = output / name
            if path.exists() or path.is_symlink():
                raise GateError("実行結果の保存先に既存ファイルがあるため実行しません。")
            # 子プロセスの起動前に開く。排他作成でリンクの差し替えも拒否する。
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            destinations.append(os.fdopen(fd, "wb"))
        process = subprocess.Popen(command, cwd=output, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   start_new_session=os.name != "nt")
    except Exception:
        for destination in destinations:
            destination.close()
        raise
    errors = []

    def drain(source, destination):
        try:
            with source, destination:
                remaining = 200 * 1024
                while data := source.read(65536):
                    destination.write(data[:remaining])
                    remaining = max(0, remaining - len(data))
        except OSError:
            errors.append(True)

    threads = [threading.Thread(target=drain, args=(stream, destination), daemon=True)
               for stream, destination in zip((process.stdout, process.stderr), destinations)]
    for thread in threads:
        thread.start()
    timed_out = False
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        if os.name == "nt":
            killed = subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)],
                                    capture_output=True, timeout=15)
            if killed.returncode != 0:
                raise GateError("時間切れのプロセスツリーを終了できませんでした。")
        else:
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
    for thread in threads:
        thread.join(timeout=5)
    if errors or any(t.is_alive() for t in threads):
        raise GateError("実行結果を保存できませんでした。")
    return {"終了コード": process.returncode, "所要時間": round(time.monotonic() - started, 3), "時間切れ": timed_out}


def _execute_run(prepared: PreparedRun) -> str:
    config = load_config()
    prepared.output.mkdir(parents=True, exist_ok=True, mode=0o700)
    manifest = prepared.output / "result.json"
    if manifest.is_symlink():
        raise GateError("実行結果の管理ファイルがリンクのため実行しません。")
    if manifest.exists():
        # MCPの再送で承認済み処理を重複実行しない。
        return _result_notice(prepared.output, prepared.output.name)
    probe = ("import socket,sys\ns=socket.socket();s.settimeout(3)\n"
             "try:\n s.connect(('1.1.1.1',443))\n"
             "except OSError:\n sys.exit(73)\n"
             "else:\n sys.exit(0)\n")
    probe_command = _sandbox_command(prepared, ["-I", "-c", probe])
    try:
        result = subprocess.run(probe_command, capture_output=True, timeout=8, cwd=prepared.output)
    except (OSError, subprocess.TimeoutExpired):
        raise GateError("通信の遮断を実測できなかったため実行しません。") from None
    if result.returncode != 73:
        raise GateError("通信を止められなかったため実行しません。隔離の起動状態も確認してください。")
    command = _sandbox_command(prepared, ["-I", str(Path(__file__).parent.resolve() / "runner.py"), str(prepared.script)])
    # 親プロセスの認証情報は子プロセスへ継承しない。
    env = {k: v for k, v in os.environ.items() if k in ("SYSTEMROOT", "SystemRoot", "WINDIR", "PATH")}
    env.update(INPUTS=json.dumps(list(map(str, prepared.copies))), OUTPUT_DIR=str(prepared.output), PYTHONIOENCODING="utf-8")
    result = _capture_process(command, prepared.output, float(config.get("run_timeout_sec", 600)), env)
    _private_write(manifest, json.dumps(result, ensure_ascii=False))
    return _result_notice(prepared.output, prepared.output.name)


def _run_metadata(folder: Path) -> dict:
    manifest = folder / "result.json"
    if manifest.is_symlink() or manifest.stat().st_size > 4096:
        raise GateError("実行結果の管理ファイルを確認できませんでした。")
    saved = json.loads(manifest.read_text(encoding="utf-8"))
    expected = {"終了コード": int, "所要時間": (int, float), "時間切れ": bool}
    if any(type(saved.get(key)) not in (types if isinstance(types, tuple) else (types,)) for key, types in expected.items()):
        raise GateError("実行結果の管理情報が正しくありません。")
    return {key: saved[key] for key in expected}


def _result_notice(folder: Path, result_id: str) -> str:
    saved = _run_metadata(folder)
    status = "成功" if saved["終了コード"] == 0 and not saved["時間切れ"] else "失敗"
    return json.dumps({"状態": status, "結果ID": result_id}, ensure_ascii=False)


@mcp.tool()
def run_script(code: str, inputs: list[str], ctx: Context,
               prepared: Annotated[PreparedRun, Resolve(prepare_run)],
               choice: Annotated[ElicitationResult[BaseModel], Resolve(ask_run)]) -> str:
    """Pythonを人の確認後に通信を遮断して実行します。INPUTSとOUTPUT_DIRを利用できます。
    結果本文は返しません。内容は show_result で改めて確認して渡してください。"""
    decision = BLOCK
    try:
        if prepared.error:
            return prepared.error
        if not isinstance(choice, AcceptedElicitation) or isinstance(choice.data, _Auto):
            return "確認者の判断で実行していません。"
        result = _execute_run(prepared)
        decision = "実行完了"
        return result
    except GateError as e:
        return str(e)
    except Exception:
        return "隔離実行に失敗しました。設定や保存先を確認してください。"
    finally:
        scan = Scan(prepared.script, "", "", [], prepared.digest) if prepared.script else None
        _log(scan, "入力スクリプト", decision, ctx.protocol_version or "", "run_script")


def scan_result(result_id: str) -> Scanned:
    try:
        if not re.fullmatch(r"[0-9T]+_[a-f0-9]{12}", result_id):
            raise GateError("結果IDの形式が正しくありません。")
        root = (_output_root(load_config()) / "runs").resolve()
        folder = (root / result_id).resolve()
        if not folder.is_relative_to(root):
            raise GateError("結果IDの場所が正しくありません。")
        parts = []
        for name, label in (("stdout.txt", "標準出力"), ("stderr.txt", "標準エラー")):
            p = folder / name
            if p.is_symlink() or not p.resolve().is_relative_to(folder) or p.stat().st_size > 200 * 1024:
                raise GateError("実行結果のファイルを確認できませんでした。")
            with p.open("rb") as f:
                parts.append(label + "\n" + f.read(200 * 1024).decode("utf-8", errors="replace"))
        metadata = _run_metadata(folder)
        files = []
        for p in folder.rglob("*"):
            if p.is_symlink() or not p.is_file():
                continue
            files.append({"名前": str(p.relative_to(folder)), "バイト数": p.stat().st_size})
            if len(files) > 1000:
                raise GateError("出力ファイル数が確認上限（1000件）を超えています。")
        metadata.update(ファイル数=len(files), ファイル=sorted(files, key=lambda x: x["名前"]))
        summary = json.dumps(metadata, ensure_ascii=False, indent=2)
        if len(summary) > 200 * 1024:
            raise GateError("実行結果の管理情報が大きすぎるため返しません。")
        parts.append("実行情報\n" + summary)
        original = "\n\n".join(parts)
        text = normalize(original)
        digest = hashlib.sha256((original + RULES_VERSION + repr(sorted(load_config().items()))).encode()).hexdigest()[:12]
        return Scanned(Scan(folder, original, text, detect(text, load_config()), digest))
    except GateError as e:
        return Scanned(None, str(e))
    except Exception:
        return Scanned(None, "結果IDに対応する保存済みの実行結果が見つかりませんでした。")


def ask_result(scanned: Annotated[Scanned, Resolve(scan_result)]):
    decision = ask_decision(scanned)
    if isinstance(decision, _Auto) and scanned.scan is not None:
        p = _write_preview(scanned.scan.path.name, scanned.scan.digest, mask(scanned.scan.text, scanned.scan.findings))
        decision = Elicit(f"実行結果を渡す前に確認してください。\n伏せ字後の全文はここで確認できます：{p}\n"
                          f"{BUTTONS}\n（照合番号 {scanned.scan.digest}）", NoChoice)
    if isinstance(decision, Elicit):
        threshold = int(load_config().get("small_count_threshold", 3))
        stdout = scanned.scan.original.split("\n\n標準エラー\n", 1)[0]
        if any(0 <= int(m.group()) < threshold for m in re.finditer(r"(?<![\w.])\d{1,9}(?![\w.])", stdout)):
            decision.message = "注意：数字が少人数の集計の可能性があります。小さい件数から個人が推測されないか確認してください。\n" + decision.message
    return decision


@mcp.tool()
def show_result(result_id: str, ctx: Context,
                scanned: Annotated[Scanned, Resolve(scan_result)],
                choice: Annotated[ElicitationResult[BaseModel], Resolve(ask_result)]) -> str:
    """保存した標準出力・標準エラー・実行情報（終了コード・時間・ファイル名・サイズ・件数）を検査し、人が承認した形でのみAIへ渡します。少人数の集計にも注意を促します。"""
    scan = scanned.scan
    decision = BLOCK
    if isinstance(choice, AcceptedElicitation):
        if isinstance(choice.data, MaskChoice):
            decision = choice.data.how
        elif isinstance(choice.data, NoChoice):
            decision = AS_IS
        elif isinstance(choice.data, _Auto):
            decision = choice.data.decision
    _log(scan, result_id, decision, ctx.protocol_version or "", "show_result")
    if scan is None:
        return scanned.error
    if decision == BLOCK:
        return "確認者の判断でAIに渡していません。"
    return mask(scan.text, scan.findings) if decision == MASK else scan.original


if __name__ == "__main__":
    mcp.run()
