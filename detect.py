"""個人情報・機密情報の検出（ルールベース。AIは使わず、PCの中だけで動く）

見逃すより、余計に拾うほうに倒している（拾いすぎても人が確認するだけで済むため）。
"""

from __future__ import annotations

import re
import tomllib
import unicodedata
from dataclasses import dataclass
from pathlib import Path

CONFIG = Path(__file__).parent / "config.toml"
RULES_VERSION = "2026-11-29.5"

CONFIDENTIAL = "機密の表示"


@dataclass
class Finding:
    kind: str   # 種類（表示名）
    start: int
    end: int
    value: str


def normalize(text: str) -> str:
    """全角の数字・記号を半角に揃える（０９０－… → 090-…）。検出と返却は揃えた本文で行う。"""
    return unicodedata.normalize("NFKC", text)


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s)


def _mynumber_ok(digits: str) -> bool:
    """マイナンバー（12桁）の検査用数字が合うか。"""
    if len(digits) != 12:
        return False
    body, check = digits[:11], int(digits[11])
    total = 0
    for n, ch in enumerate(reversed(body), start=1):
        q = n + 1 if n <= 6 else n - 5
        total += int(ch) * q
    r = total % 11
    return check == (0 if r <= 1 else 11 - r)


def _luhn_ok(digits: str) -> bool:
    """クレジットカード番号の検査（Luhn）。"""
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d = d * 2 - 9 if d * 2 > 9 else d * 2
        total += d
    return total % 10 == 0


# 数字のかたまり同士をつなぐ区切り：空白・ハイフンを2文字まで。
# タブ（Excelのセル境界）と改行（行の境目）ではつながない。表の別々の数字をカード番号と誤認しないため
_SEP = re.compile(r"[ -]{1,2}")


def _number_candidates(text: str) -> list[Finding]:
    """カード番号・マイナンバー：区切りでつながった数字のかたまりを、かたまり単位で組み合わせて検査する。
    （正規表現で長く取りすぎて見逃す問題を避けるため、かたまりの境目でだけ切る）"""
    groups = list(re.finditer(r"\d+", text))
    runs: list[list[re.Match]] = []
    for g in groups:
        if runs and _SEP.fullmatch(text[runs[-1][-1].end():g.start()]):
            runs[-1].append(g)
        else:
            runs.append([g])
    out: list[Finding] = []
    for run in runs:
        for i in range(len(run)):
            digits = ""
            for j in range(i, len(run)):
                digits += run[j].group()
                if len(digits) > 19:
                    break
                s, e = run[i].start(), run[j].end()
                if len(set(digits)) == 1:
                    continue  # 0000… のような同じ数字の並びは番号として扱わない
                if 13 <= len(digits) <= 19 and _luhn_ok(digits):
                    out.append(Finding("カード番号", s, e, text[s:e]))
                elif len(digits) == 12 and _mynumber_ok(digits):
                    out.append(Finding("マイナンバー", s, e, text[s:e]))
    return out


# (種類, 正規表現, 追加の検査)。カード番号・マイナンバーは _number_candidates で探す
_RULES = [
    ("メールアドレス", re.compile(r"([\w.+-]+@[\w-]+(?:\.[\w-]+)+)"), None),
    ("電話番号", re.compile(
        r"((?:\+81[ -]?|(?<!\d)0)\d{1,4}[ -]?\d{1,4}[ -]?\d{3,4}(?!\d))"), lambda s: 10 <= len(_digits(s)) <= 12 and len(set(_digits(s))) > 1),
    ("郵便番号", re.compile(r"(〒\s?\d{3}-?\d{4,}|(?<!\d)\d{3}-\d{4}(?!\d))"), None),
    ("口座番号", re.compile(r"(口座(?:番号)?[^\d\r\n\t]{0,12}?\d{6,8}(?!\d))"), None),
]

# 見出し語も含めて伏せる。表の行・セルをまたいで番号をつなげない。
_GAP = r"[^\d\r\n\t]{0,12}?"
for _kind, _heading, _number in [
    ("運転免許証番号", r"免許証番号|免許番号|運転免許", r"\d(?:[ -]?\d){11}(?!\d)"),
    ("旅券番号", r"旅券番号|パスポート番号|旅券|パスポート", r"[A-Za-z]{2}\d{7}(?![A-Za-z0-9])"),
    ("基礎年金番号", r"基礎年金番号|年金番号", r"\d{4}[ -]?\d{6}(?!\d)"),
    ("住民票コード", r"住民票コード", r"\d{11}(?!\d)"),
    ("保険証の番号", r"保険者番号|被保険者番号|記号・番号|保険証", r"\d{6,8}(?!\d)(?:[^\d\r\n\t]{0,12}\d{6,8}(?!\d))*"),
]:
    _RULES.append((_kind, re.compile(r"((?:" + _heading + r")" + _GAP + _number + r")"), None))

_RULES.extend([
    # 短い「記号」と6〜8桁の「番号」が並ぶ保険証も、組み合わせ全体を伏せる。
    ("保険証の番号", re.compile(r"((?:保険証|記号・番号|被保険者番号)" + _GAP + r"\d{1,5}[^\d\r\n\t]{1,12}\d{6,8}(?!\d))"), None),
    ("在留カード番号", re.compile(r"((?<![A-Za-z0-9])[A-Za-z]{2}\d{8}[A-Za-z]{2}(?![A-Za-z0-9]))"), None),
    ("認証情報", re.compile(r"((?<![\w-])(?:sk-[A-Za-z0-9_-]{17,}|AKIA[A-Z0-9]{16}(?![A-Z0-9])|(?:ghp_|github_pat_)[A-Za-z0-9_]+|xox[abpr]-[A-Za-z0-9-]+))"), None),
    ("認証情報", re.compile(r"(-----BEGIN (?P<keytype>(?:[A-Z0-9]+ )?PRIVATE KEY)-----[\s\S]*?-----END (?P=keytype)-----)"), None),
    ("認証情報", re.compile(r"((?:password|passwd|pwd|パスワード|暗証番号)[ \t]*[:=：][ \t]*[^\s]+)", re.IGNORECASE), None),
])


def load_config() -> dict:
    if CONFIG.exists():
        return tomllib.loads(CONFIG.read_text(encoding="utf-8"))
    return {}


def detect(text: str, config: dict) -> list[Finding]:
    """text は normalize() 済みであること。重なった候補は1つの範囲にまとめる。"""
    cands: list[Finding] = _number_candidates(text)
    for kind, pattern, check in _RULES:
        for m in pattern.finditer(text):
            s, e = m.start(1), m.end(1)
            if check is None or check(m.group(1)):
                cands.append(Finding(kind, s, e, text[s:e]))
    for word in config.get("confidential_words", []):
        for m in re.finditer(re.escape(normalize(word)), text, flags=re.IGNORECASE):
            cands.append(Finding(CONFIDENTIAL, m.start(), m.end(), m.group()))
    for word in config.get("watch_terms", []):
        for m in re.finditer(re.escape(normalize(word)), text):
            cands.append(Finding("登録した語", m.start(), m.end(), m.group()))

    # 重なりをまとめる：範囲は和集合、種類は長いほうを採る（機密の表示は常に残す）
    cands.sort(key=lambda f: (f.start, -(f.end - f.start)))
    merged: list[Finding] = []
    for f in cands:
        if merged and f.start < merged[-1].end:
            cur = merged[-1]
            if f.kind == CONFIDENTIAL or (cur.kind != CONFIDENTIAL and f.end - f.start > cur.end - cur.start):
                cur.kind = f.kind
            cur.end = max(cur.end, f.end)
            cur.value = text[cur.start:cur.end]
        else:
            merged.append(Finding(f.kind, f.start, f.end, f.value))
    return merged


def mask(text: str, findings: list[Finding]) -> str:
    out, pos = [], 0
    for f in findings:
        out.append(text[pos:f.start])
        out.append(f"［{f.kind}］")
        pos = f.end
    out.append(text[pos:])
    return "".join(out)


def preview(f: Finding) -> str:
    """フォームに出す見本。値はほぼ見せない（数字は末尾2桁、言葉は先頭1文字と文字数）。"""
    v = re.sub(r"\s+", " ", f.value)
    if re.search(r"\d", v) and f.kind not in (CONFIDENTIAL, "登録した語"):
        d = _digits(v)
        return "*" * max(len(d) - 2, 1) + d[-2:] if len(d) > 4 else "*" * len(d)
    if len(v) <= 1:
        return "*"
    return v[0] + "*" * (len(v) - 1)
