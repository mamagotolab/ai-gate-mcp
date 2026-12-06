"""回帰テスト：Codexレビュー（2026-11-29）の再現例を失敗させないこと。"""
import asyncio
import sys
from pathlib import Path

import openpyxl
import pytest
from mcp import types
from mcp.client.client import Client

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import detect  # noqa: E402
import server  # noqa: E402

CONF = {"confidential_words": ["社外秘", "極秘"], "watch_terms": ["極秘案件"]}


def kinds(text, conf=CONF):
    return [f.kind for f in detect.detect(detect.normalize(text), conf)]


def masked(text, conf=CONF):
    t = detect.normalize(text)
    return detect.mask(t, detect.detect(t, conf))


# ---- 検出ルール ----
@pytest.mark.parametrize("text", ["123456789018", "1234 5678 9018", "1234-5678-9018",
                                  "12 34 56 78 90 18", "2026 123456789018", "１２３４５６７８９０１８"])
def test_mynumber(text):
    assert "マイナンバー" in kinds(text)
    assert "9018" not in masked(text).replace("2026", "")


@pytest.mark.parametrize("text", ["4111-1111-1111-1111", "4111 1111 1111 1111", "3782 822463 10005"])
def test_card(text):
    assert kinds(text) == ["カード番号"]
    assert "1111" not in masked(text) and "10005" not in masked(text)


@pytest.mark.parametrize("text", ["0312345678", "090 1234 5678", "+81-90-1234-5678",
                                  "０９０１２３４５６７８", "０９０－１２３４－５６７８", "03-1234-5678"])
def test_phone(text):
    assert kinds(text) == ["電話番号"]


def test_postal_no_leftover():
    assert masked("〒12345678") != "［郵便番号］8"


@pytest.mark.parametrize("text", ["口座番号:普通:1234567", "口座番号:123456", "口座番号 普通 1234567"])
def test_account(text):
    assert "口座番号" in kinds(text)


def test_overlap_takes_union():
    assert masked("極秘案件") == "［機密の表示］"


def test_preview_hides_values():
    f = detect.Finding("登録した語", 0, 1, "A")
    assert detect.preview(f) == "*"
    f = detect.Finding("電話番号", 0, 12, "090-1234-5678")
    assert detect.preview(f).endswith("78") and "1234" not in detect.preview(f)


# ---- サーバ（フォームの応答を差し替えて呼ぶ） ----
@pytest.fixture
def env(tmp_path, monkeypatch):
    conf = {**CONF, "allowed_dirs": [str(tmp_path)], "confirm_when_clean": True, "max_bytes": 100_000}
    monkeypatch.setattr(server, "load_config", lambda: conf)
    monkeypatch.setattr(server, "LOG", tmp_path / "log.csv")
    return tmp_path


def answer_for(params, answer):
    """テスト用の回答。「渡さない」は Decline、それ以外は Accept（渡し方の項目があれば埋める）。"""
    if answer in ("cancel", "decline", "渡さない"):
        return types.ElicitResult(action="decline" if answer == "渡さない" else answer)
    props = params.requested_schema.get("properties", {})
    return types.ElicitResult(action="accept", content={"how": answer} if "how" in props else {})


def call(path, answer, on_ask=None):
    asked = []

    async def on_elicit(ctx, params):
        asked.append(params)
        if on_ask:
            on_ask()
        return answer_for(params, answer)

    async def run():
        async with Client(server.mcp, elicitation_callback=on_elicit) as c:
            r = await c.call_tool("read_document", {"path": str(path)})
            return r.content[0].text, asked

    return asyncio.run(run())


def test_clean_doc_still_asks(env):
    p = env / "a.json"
    p.write_text('{"api_key":"sk-demo-secret"}')
    text, asked = call(p, "渡さない")
    assert asked and "sk-demo" not in text


def test_confidential_has_no_mask_option(env):
    p = env / "b.txt"
    p.write_text("社外秘\n未公開買収価格は100億円")
    text, asked = call(p, "渡さない")
    assert "how" not in asked[0].requested_schema.get("properties", {})  # 伏せ字の選択肢を出さない
    assert "100億円" not in text


def test_swap_after_confirm_is_asked_again(env):
    """確認中に中身が差し替わったら、承認は使い回さず新しい文書IDで聞き直す。"""
    p = env / "c.txt"
    p.write_text("a@example.test\nPUBLIC")
    state = {"n": 0}

    def swap():
        state["n"] += 1
        if state["n"] == 1:
            p.write_text("a@example.test\nNEW_SECRET")

    # 1回目は「そのまま渡す」、聞き直された2回目で「渡さない」を選ぶ
    answers = iter(["そのまま渡す", "渡さない"])
    asked = []

    async def on_elicit(ctx, params):
        asked.append(params.message)
        swap()
        return answer_for(params, next(answers))

    async def run():
        async with Client(server.mcp, elicitation_callback=on_elicit) as c:
            return (await c.call_tool("read_document", {"path": str(p)})).content[0].text

    text = asyncio.run(run())
    assert len(asked) == 2 and asked[0].splitlines()[-1] != asked[1].splitlines()[-1]  # 照合番号が変わる
    assert "NEW_SECRET" not in text and "PUBLIC" not in text


def test_outside_allowed_dir(env, tmp_path_factory):
    other = tmp_path_factory.mktemp("private") / "x.txt"
    other.write_text("secret")
    text, asked = call(other, "そのまま渡す")
    assert not asked and "secret" not in text
    link = env / "link.txt"
    link.symlink_to(other)
    text, asked = call(link, "そのまま渡す")
    assert not asked and "secret" not in text


@pytest.mark.parametrize("answer", ["cancel", "decline", "渡さない"])
def test_block(env, answer):
    p = env / "d.txt"
    p.write_text("090-1234-5678")
    text, _ = call(p, answer)
    assert "1234" not in text


def test_mask(env):
    p = env / "e.txt"
    p.write_text("電話 090-1234-5678 メール x@example.com")
    text, _ = call(p, "伏せ字にして渡す")
    assert "1234" not in text and "example" not in text and "［電話番号］" in text


def test_excel_leading_zero(env):
    p = env / "f.xlsx"
    wb = openpyxl.Workbook()
    c = wb.active["A1"]
    c.value, c.number_format = 9012345678, "00000000000"
    wb.save(p)
    text, asked = call(p, "伏せ字にして渡す")
    assert "電話番号" in asked[0].message and "9012345678" not in text


def test_utf16(env):
    p = env / "g.txt"
    p.write_bytes("社外秘".encode("utf-16"))
    _, asked = call(p, "渡さない")
    assert "機密の表示" in asked[0].message


def test_too_large(env):
    p = env / "h.txt"
    p.write_text("x" * 200_000)
    text, asked = call(p, "そのまま渡す")
    assert not asked and "大きすぎる" in text


# ---- 2回目のレビュー（2026-11-29）の再現例 ----
@pytest.mark.parametrize("text", ["4111111111111111 2026年", "4111111111111111 1", "カード4111-1111-1111-1111、2026年"])
def test_card_followed_by_digits(text):
    assert "カード番号" in kinds(text)
    assert "41111111" not in masked(text).replace("-", "").replace(" ", "")


def test_long_digit_run_not_partially_masked():
    assert "［カード番号］1" not in masked("10000000000000000901")


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_concurrent_same_path(env, mode):
    """Aの確認中にBが同じファイル（中身は差し替え後）を読んでも、Aに未承認の本文は返らない。"""
    p = env / "shared.txt"
    p.write_text("a@example.test\nPUBLIC")
    b_asked = asyncio.Event()

    async def on_elicit(ctx, params):
        if "PUBLIC" in _peek(p) and not b_asked.is_set() and "first" not in seen:
            seen.add("first")
            p.write_text("社外秘\nNEW_SECRET")
            await asyncio.wait_for(b_asked.wait(), 5)
            return answer_for(params, "そのまま渡す")
        b_asked.set()
        return answer_for(params, "渡さない")

    seen: set[str] = set()

    async def run():
        async with Client(server.mcp, mode=mode, elicitation_callback=on_elicit) as c:
            a, b = await asyncio.gather(
                c.call_tool("read_document", {"path": str(p)}),
                _later(c.call_tool, "read_document", {"path": str(p)}))
            return a.content[0].text, b.content[0].text

    a, b = asyncio.run(run())
    assert "NEW_SECRET" not in a and "NEW_SECRET" not in b


def _peek(p):
    return p.read_text()


async def _later(fn, *args):
    await asyncio.sleep(0.2)
    return await fn(*args)


def test_cache_cleared_on_invalid_answer(env):
    p = env / "i.txt"
    p.write_text("社外秘\nRAW_SECRET")
    call(p, "伏せ字にして渡す")  # 機密文書では選べない答え
    assert not hasattr(server, "_scans")  # 本文を呼び出しの外に持たない作りになっていること


def test_excel_hyphen_format(env):
    p = env / "j.xlsx"
    wb = openpyxl.Workbook()
    c = wb.active["A1"]
    c.value, c.number_format = 9012345678, "000-0000-0000"
    wb.save(p)
    _, asked = call(p, "渡さない")
    assert "電話番号" in asked[0].message


def test_excel_huge_dimension(env):
    p = env / "k.xlsx"
    wb = openpyxl.Workbook()
    wb.active["XFD1048576"] = "x"
    wb.save(p)
    text, asked = call(p, "そのまま渡す")
    assert not asked and "広すぎる" in text


def test_as_is_keeps_original_characters(env):
    p = env / "l.txt"
    p.write_text("①ＡＢＣ 090-1234-5678")
    text, _ = call(p, "そのまま渡す")
    assert "①ＡＢＣ" in text


# ---- 3回目のレビュー（2026-11-29）：表の数字の誤検出 ----
@pytest.mark.parametrize("text", ["1007\t1008\t1009\t1010\t1011\t1012",
                                  "\n".join(f"2026-11-{d:02d}" for d in range(1, 31)),
                                  "0000000000000000", "000000000000"])
def test_table_numbers_not_masked(text):
    assert kinds(text) == []


def test_known_limit_numbers_split_by_newline_or_tab():
    """既知の弱点：改行・タブをまたいで書かれた番号は見つけない（表の誤検出を避けるための割り切り）。"""
    assert kinds("4111\n1111\n1111\n1111") == []

# ---- 追加仕様：検出と全文確認 ----
@pytest.mark.parametrize(('text', 'kind'), [
    ('免許証番号: 9876-5432-1098', '運転免許証番号'),
    ('パスポート番号: AB1234567', '旅券番号'),
    ('年金番号: 9876-543210', '基礎年金番号'),
    ('住民票コード: 98765432109', '住民票コード'),
    ('AB12345678CD', '在留カード番号'),
    ('保険証 記号: 123456 番号: 7654321', '保険証の番号'),
    ('sk-' + 'a' * 24, '認証情報'),
    ('AKIA' + 'A1' * 8, '認証情報'),
    ('ghp_' + 'a' * 36, '認証情報'),
    ('github_pat_' + 'a' * 40, '認証情報'),
    ('xoxb-' + '1234567890-abcdef', '認証情報'),
    ('-----BEGIN RSA PRIVATE KEY-----\nsecret\n-----END RSA PRIVATE KEY-----', '認証情報'),
    ('password = TOP_SECRET', '認証情報'),
    ('暗証番号：1234', '認証情報'),
])
def test_added_detection(text, kind):
    assert kind in kinds(text)
    assert 'TOP_SECRET' not in masked(text)
    assert 'secret' not in masked(text)
    assert masked(text) == f'［{kind}］'


def test_license_requires_heading():
    assert '運転免許証番号' not in kinds('987654321098')


def test_full_preview_and_cleanup(env, monkeypatch):
    import os
    import time
    monkeypatch.setattr(server, 'ROOT', env)
    previews = env / 'previews'
    previews.mkdir()
    old = previews / 'old.txt'
    old.write_text('古いもの')
    os.utime(old, (time.time() - 90000,) * 2)
    p = env / 'preview.txt'
    p.write_text('電話 090-1234-5678\n最後の行')
    text, asked = call(p, '渡さない')
    files = list(previews.glob('preview.txt.*.伏せ字.txt'))
    assert len(files) == 1 and not old.exists()
    assert '1234' not in files[0].read_text()
    assert '最後の行' in files[0].read_text()
    assert str(files[0].resolve()) in asked[0].message
    assert '元のファイル' in asked[0].message


def call_tool(name, arguments, answer='伏せ字にして渡す', on_ask=None):
    asked = []

    async def on_elicit(ctx, params):
        asked.append(params)
        if on_ask:
            on_ask(params)
        return answer_for(params, answer)

    async def run():
        async with Client(server.mcp, elicitation_callback=on_elicit) as c:
            result = await c.call_tool(name, arguments)
            assert not result.is_error, result.content
            return result.content[0].text, asked

    return asyncio.run(run())


@pytest.fixture
def new_env(env, monkeypatch):
    monkeypatch.setattr(server, 'ROOT', env)
    conf = server.load_config()
    conf.update(profile_max_bytes=2_000_000_000, output_dir=str(env / 'outputs'), run_timeout_sec=0.2)
    return env


def test_profile_large_csv(new_env):
    import csv
    import json
    p = new_env / 'large.csv'
    with p.open('w', newline='') as f:
        w = csv.writer(f)
        w.writerow(['番号', 'メール', '空欄', '日付'])
        for i in range(100_000):
            w.writerow([i, 'a@example.test', '', '2026-11-29'])
    text, asked = call_tool('profile_file', {'path': str(p)})
    data = json.loads(text)
    sheet = data['シート'][0]
    assert sheet['行数'] == 100_000
    assert sheet['列'][1]['空でない件数'] == 100_000
    assert sheet['列'][1]['検出件数']['メールアドレス'] == 100_000
    assert sheet['列'][1]['個人情報らしい列']
    assert sheet['列'][2]['空でない件数'] == 0
    assert sheet['列'][3]['型の推定'] == '日付'
    assert len(sheet['先頭5行']) == 5 and 'example.test' not in text
    assert asked and '列名' in asked[0].message


@pytest.mark.parametrize('encoding', ['cp932', 'utf-16', 'utf-8-sig'])
def test_profile_encoding(new_env, encoding):
    import json
    p = new_env / 'encoding.csv'
    p.write_bytes('名前,電話\n架空太郎,090-1234-5678\n'.encode(encoding))
    text, _ = call_tool('profile_file', {'path': str(p)})
    assert json.loads(text)['シート'][0]['行数'] == 1
    assert '［電話番号］' in text


def test_profile_decline(new_env):
    p = new_env / 'secret.csv'
    p.write_text('名前\n架空太郎\n')
    text, _ = call_tool('profile_file', {'path': str(p)}, '渡さない')
    assert '架空太郎' not in text and '名前' not in text


def test_mask_columns_and_xlsx(new_env):
    import csv
    import json
    p = new_env / 'book.xlsx'
    wb = openpyxl.Workbook()
    wb.active.append(['名前', 'メール'])
    wb.active.append(['架空太郎', 'a@example.test'])
    wb.create_sheet('別表').append(['名前', 'メール'])
    wb['別表'].append(['架空花子', 'b@example.test'])
    wb.save(p)
    text, asked = call_tool('mask_file', {'path': str(p), 'mask_columns': ['名前']})
    data = json.loads(text)
    assert not asked and data['行数'] == 2 and len(data['出力ファイル']) == 2
    for output in data['出力ファイル']:
        rows = list(csv.reader(Path(output).open(encoding='utf-8-sig')))
        assert rows[1] == ['［伏せた列］', '［メールアドレス］']
    profile, _ = call_tool('profile_file', {'path': str(p)})
    assert len(json.loads(profile)['シート']) == 2


def test_mask_unknown_column_no_output(new_env):
    p = new_env / 'a.csv'
    p.write_text('名前\n架空太郎\n')
    text, _ = call_tool('mask_file', {'path': str(p), 'mask_columns': ['不存在']})
    assert '列' in text and not list(new_env.glob('outputs/masked/*'))


@pytest.mark.parametrize('case, allowed', [('no_rule', False), ('disabled', False), ('valid', True)])
def test_windows_firewall(new_env, monkeypatch, case, allowed):
    import subprocess
    conf = server.load_config()
    conf['windows_python'] = str(new_env / 'python.exe')
    Path(conf['windows_python']).write_bytes(b'')
    def fake_run(command, **kwargs):
        assert 'Get-NetFirewallProfile' in command[-1]
        assert 'Get-NetFirewallRule' in command[-1]
        assert 'Outbound' in command[-1] and 'Block' in command[-1]
        data = firewall_json(conf['windows_python'])
        if case == 'no_rule':
            data['Rules'] = []
        elif case == 'disabled':
            data['Profiles'][0]['Enabled'] = False
        import json
        return subprocess.CompletedProcess(command, 0, json.dumps(data), '')
    monkeypatch.setattr(server.subprocess, 'run', fake_run)
    if allowed:
        assert server._windows_python(conf) == Path(conf['windows_python']).resolve()
    else:
        with pytest.raises(server.GateError):
            server._windows_python(conf)


def test_run_decline(new_env, monkeypatch):
    monkeypatch.setattr(server, '_execute_run', lambda p: pytest.fail('拒否したコードを実行しました'))
    p = new_env / 'input.csv'
    p.write_text('値\n1\n')
    text, asked = call_tool('run_script', {'code': 'raise RuntimeError("SECRET")', 'inputs': [str(p)]}, '渡さない')
    assert asked and 'SECRET' not in text
    assert list((new_env / 'scripts').glob('*.py'))
    assert '隔離' in asked[0].message and '照合番号' in asked[0].message


def test_run_invalid_input_before_write(new_env):
    text, asked = call_tool('run_script', {'code': 'print(1)', 'inputs': ['/etc/passwd']})
    assert not asked and '許可' in text and not (new_env / 'scripts').exists()


def test_run_network_probe_connected_rejects(new_env, monkeypatch):
    monkeypatch.setattr(server, '_sandbox_command', lambda p, payload: [sys.executable, '-c', 'pass'])
    p = new_env / 'input.txt'
    p.write_text('入力')
    text, _ = call_tool('run_script', {'code': 'print("SECRET")', 'inputs': [str(p)]}, 'そのまま渡す')
    assert '通信を止められなかったため実行しません' in text
    assert 'SECRET' not in text


def test_show_result_failed_run_scans_stderr(new_env):
    # 失敗した実行でも、標準出力が無害で標準エラーにだけ機密が出るケースを伏せる。
    import json
    folder = new_env / 'outputs' / 'runs' / ('20261206_' + 'b' * 12)
    folder.mkdir(parents=True)
    (folder / 'stdout.txt').write_text('合計,120\n')
    (folder / 'stderr.txt').write_text('ValueError: invalid row 3: password=SECRET\n')
    (folder / 'result.json').write_text(json.dumps({'終了コード': 1, '所要時間': 0.1, '時間切れ': False}))
    text, asked = call_tool('show_result', {'result_id': folder.name})
    # 標準エラーも検査対象として伏せ字つきで渡り、機密そのものは出ない。
    assert 'invalid row 3' in text and 'SECRET' not in text
    assert asked and 'previews' in asked[0].message
    blocked, _ = call_tool('show_result', {'result_id': folder.name}, '渡さない')
    assert 'SECRET' not in blocked and '合計' not in blocked


def test_show_result_confirmation(new_env):
    import json
    folder = new_env / 'outputs' / 'runs' / ('20261129_' + 'a' * 12)
    folder.mkdir(parents=True)
    (folder / 'stdout.txt').write_text('メール a@example.test\n人数,2\n')
    (folder / 'stderr.txt').write_text('password=SECRET')
    (folder / 'result.json').write_text(json.dumps({'終了コード': 0, '所要時間': 0.1, '時間切れ': False}))
    text, asked = call_tool('show_result', {'result_id': folder.name})
    assert 'example.test' not in text and 'SECRET' not in text
    assert '少人数' in asked[0].message and 'previews' in asked[0].message
    blocked, _ = call_tool('show_result', {'result_id': folder.name}, '渡さない')
    assert '人数' not in blocked


def test_show_result_bad_id(new_env):
    text, asked = call_tool('show_result', {'result_id': '../../etc'})
    assert not asked and '結果ID' in text


@pytest.mark.parametrize('code, forbidden', [
    ('import sys; sys.audit("socket.connect", None, ("1.1.1.1",443))', 'socket.connect'),
    ('import subprocess; subprocess.run(["echo", "x"])', 'subprocess.Popen'),
    ('import os; os.system("echo x")', 'os.system'),
    ('import os; os.execv("/bin/echo", ["echo", "x"])', 'os.exec'),
    ('import os; os.spawnv(os.P_WAIT, "/bin/echo", ["echo", "x"])', 'os.fork'),
])
def test_runner_audit(new_env, code, forbidden):
    import subprocess
    p = new_env / 'audit.py'
    p.write_text(code)
    result = subprocess.run([sys.executable, str(ROOT / 'runner.py'), str(p)], capture_output=True, timeout=5)
    assert result.returncode != 0 and '禁止'.encode() in result.stderr


def test_timeout_and_capture_limit(new_env):
    import json
    p = new_env / 'slow.py'
    p.write_text('import time\nprint("x" * 300000, flush=True)\ntime.sleep(5)')
    result = server._capture_process([sys.executable, str(p)], new_env, 0.1)
    assert result['時間切れ']
    assert (new_env / 'stdout.txt').stat().st_size == 200 * 1024


def test_linux_command_policy(new_env):
    p = new_env / 'input.txt'
    p.write_text('入力')
    prepared = server.prepare_run('print(1)', [str(p)])
    command = server._linux_command(prepared, ['-c', 'pass'])
    assert '--unshare-net' in command and '--unshare-pid' in command
    assert '--die-with-parent' in command
    assert command[command.index('--ro-bind') + 1:command.index('--ro-bind') + 3] == ['/usr', '/usr']
    assert '--tmpfs' in command


@pytest.mark.parametrize('suffix, content', [('.tsv', '名前\t電話\n架空太郎\t090-1234-5678\n'),
                                              ('.csv', '名前,電話\n架空太郎,090-1234-5678\n')])
def test_mask_text_tables(new_env, suffix, content):
    import csv
    import json
    p = new_env / ('table' + suffix)
    p.write_text(content)
    text, asked = call_tool('mask_file', {'path': str(p), 'mask_columns': ['名前']})
    data = json.loads(text)
    assert data['行数'] == 1 and data['検出件数'] == {'電話番号': 1}
    rows = list(csv.reader(Path(data['出力ファイル'][0]).open(encoding='utf-8-sig')))
    assert rows[1] == ['［伏せた列］', '［電話番号］'] and not asked


def test_clean_preview(new_env):
    p = new_env / 'clean.txt'
    p.write_text('確認が必要な本文')
    _, asked = call(p, '渡さない')
    assert 'previews' in asked[0].message
    assert list((new_env / 'previews').glob('*.txt'))[0].read_text() == p.read_text()


def test_profile_headers_masked_and_empty(new_env):
    import json
    p = new_env / 'headers.csv'
    p.write_text('a@example.test,名前\n')
    text, _ = call_tool('profile_file', {'path': str(p)})
    data = json.loads(text)['シート'][0]
    assert data['行数'] == 0 and 'example.test' not in text
    assert data['列'][1]['個人情報らしい列']


def test_table_limits_and_outside(new_env):
    p = new_env / 'big.csv'
    p.write_text('a\nb\n')
    server.load_config()['profile_max_bytes'] = 1
    text, asked = call_tool('profile_file', {'path': str(p)})
    assert not asked and 'サイズ' in text
    text, asked = call_tool('mask_file', {'path': '/etc/passwd'})
    assert not asked and '許可' in text


def test_log_migration_and_no_values(new_env):
    import csv
    log = server.LOG
    with log.open('w', newline='', encoding='utf-8-sig') as f:
        w = csv.writer(f)
        w.writerow(['日時', 'OSユーザー', 'ファイル', '文書ID', 'ルール版', '見つかったもの', '判断', '接続方式'])
        w.writerow(['旧日時', '利用者', 'ファイル', '識別子', '版', 'なし', '判断', '方式'])
    p = new_env / 'log.csv'
    # ログと入力は別のファイルにする。
    p = new_env / 'document.csv'
    p.write_text('メール\na@example.test\na@example.test\n')
    call_tool('mask_file', {'path': str(p)})
    rows = list(csv.DictReader(log.open(encoding='utf-8-sig')))
    assert rows[0]['ツール名'] == 'read_document'
    assert rows[1]['ツール名'] == 'mask_file'
    assert 'メールアドレス2' in rows[1]['見つかったもの']
    assert 'example.test' not in log.read_text(encoding='utf-8-sig')


def test_show_result_always_confirms(new_env):
    import json
    server.load_config()['confirm_when_clean'] = False
    folder = new_env / 'outputs' / 'runs' / ('20261129_' + 'b' * 12)
    folder.mkdir(parents=True)
    (folder / 'result.json').write_text(json.dumps({'終了コード': 0, '所要時間': 0.1, '時間切れ': False}))
    (folder / 'stdout.txt').write_text('承認前の結果')
    (folder / 'stderr.txt').write_text('')
    text, asked = call_tool('show_result', {'result_id': folder.name}, '渡さない')
    assert asked and '承認前の結果' not in text


def test_run_flow_with_process_replacement(new_env, monkeypatch):
    import json
    def command(prepared, payload):
        if '-c' in payload:
            return [sys.executable, '-c', 'raise SystemExit(73)']
        return [sys.executable, *payload]
    monkeypatch.setattr(server, '_sandbox_command', command)
    p = new_env / 'input.txt'
    p.write_text('a@example.test')
    code = ('from pathlib import Path\n'
            'print(Path(INPUTS[0]).read_text())\n'
            'Path(OUTPUT_DIR, "集計.csv").write_text("人数\\n2\\n")\n')
    text, asked = call_tool('run_script', {'code': code, 'inputs': [str(p)]}, 'そのまま渡す')
    data = json.loads(text)
    assert data['状態'] == '成功' and set(data) == {'状態', '結果ID'}
    shown, _ = call_tool('show_result', {'result_id': data['結果ID']})
    assert '［メールアドレス］' in shown and 'example.test' not in shown
    assert '集計.csv' in shown and '終了コード' in shown


def test_run_input_changed_during_confirmation(new_env, monkeypatch):
    seen = []
    def execute(prepared):
        seen.append(prepared.copies[0].read_text())
        return '実行完了'
    monkeypatch.setattr(server, '_execute_run', execute)
    p = new_env / 'input.txt'
    p.write_text('古い入力')
    def change(params):
        p.write_text('新しい入力')
    text, asked = call_tool('run_script', {'code': 'print(1)', 'inputs': [str(p)]}, 'そのまま渡す', change)
    assert len(asked) == 2 and seen == ['新しい入力']
    assert asked[0].message.split('照合番号')[1] != asked[1].message.split('照合番号')[1]


@pytest.mark.parametrize('scenario', ['network', 'readonly', 'timeout'])
def test_linux_real_isolation_or_fail_closed(new_env, scenario):
    """隔離可能なら実動作、作業環境に権限がなければ実行拒否を検証する。"""
    import json
    import platform
    import subprocess
    if platform.system() != 'Linux':
        pytest.skip('Linuxの実隔離テストです。')
    p = new_env / 'input.txt'
    p.write_text('原本')
    code = {
        'network': 'import socket\ntry:\n socket.create_connection(("1.1.1.1",443),timeout=1)\nexcept OSError:\n print("遮断を確認")\nelse:\n raise RuntimeError("通信できました")',
        # 隔離内の /tmp は使い捨て領域なので「書けた」ように見えることがある。判定は原本が無傷かで行う
        'readonly': f'from pathlib import Path\ntry:\n Path({str(p)!r}).write_text("変更")\nexcept OSError:\n print("書込拒否を確認")',
        'timeout': 'while True: pass',
    }[scenario]
    text, _ = call_tool('run_script', {'code': code, 'inputs': [str(p)]}, 'そのまま渡す')
    if '実行しません' in text:
        # 実測の起動失敗を「通信遮断成功」と誤認しないこと。
        assert '通信' in text or 'bubblewrap' in text
        assert not list(new_env.glob('outputs/runs/*/result.json'))
    else:
        data = json.loads(text)
        assert data['状態'] == ('失敗' if scenario == 'timeout' else '成功')
        saved = json.loads(next(new_env.glob('outputs/runs/*/result.json')).read_text())
        assert saved['時間切れ'] if scenario == 'timeout' else saved['終了コード'] == 0
    assert p.read_text() == '原本'


def test_result_metadata_does_not_return_arbitrary_content(new_env):
    import json
    folder = new_env / 'result'
    folder.mkdir()
    (folder / 'result.json').write_text(json.dumps({'終了コード': 0, '所要時間': 1.0, '時間切れ': False, '本文': '未承認の本文'}))
    assert '未承認の本文' not in server._result_notice(folder, '結果ID')


def test_unsupported_os_refuses(new_env, monkeypatch):
    monkeypatch.setattr(server.platform, 'system', lambda: 'Darwin')
    p = new_env / 'input.txt'
    p.write_text('入力')
    text, _ = call_tool('run_script', {'code': 'print("本文")', 'inputs': [str(p)]}, 'そのまま渡す')
    assert 'このOS' in text and not list(new_env.glob('outputs/runs/*/result.json'))


def test_bwrap_missing_refuses(new_env, monkeypatch):
    monkeypatch.setattr(server.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(server.shutil, 'which', lambda _: None)
    text, _ = call_tool('run_script', {'code': 'print(1)', 'inputs': []}, 'そのまま渡す')
    assert 'bwrap' in text and not list(new_env.glob('outputs/runs/*/result.json'))


def test_windows_check_failure(new_env, monkeypatch):
    python = new_env / 'python.exe'
    python.touch()
    def fail(*args, **kwargs):
        raise OSError('外部コマンドに含まれる秘密')
    monkeypatch.setattr(server.subprocess, 'run', fail)
    with pytest.raises(server.GateError, match='確認できない'):
        server._windows_python({'windows_python': str(python)})


def test_run_manifest_symlink_does_not_overwrite_original(new_env, monkeypatch):
    def command(prepared, payload):
        return [sys.executable, '-c', 'raise SystemExit(73)'] if '-c' in payload else [sys.executable, *payload]
    monkeypatch.setattr(server, '_sandbox_command', command)
    p = new_env / 'original.txt'
    p.write_text('変更してはいけない原本')
    code = 'from pathlib import Path\nPath(OUTPUT_DIR, "result.json").symlink_to(INPUTS[0])'
    text, _ = call_tool('run_script', {'code': code, 'inputs': [str(p)]}, 'そのまま渡す')
    snapshots = list(new_env.glob('scripts/*.inputs/*'))
    assert snapshots and snapshots[0].read_text() == '変更してはいけない原本'
    assert p.read_text() == '変更してはいけない原本'


def test_capture_refuses_existing_symlink(new_env):
    original = new_env / 'original.txt'
    original.write_text('原本')
    output = new_env / 'output'
    output.mkdir()
    (output / 'stdout.txt').symlink_to(original)
    with pytest.raises((server.GateError, OSError)):
        server._capture_process([sys.executable, '-c', 'print("変更")'], output, 1)
    assert original.read_text() == '原本'


@pytest.mark.parametrize('text', ['保険証 記号: 12 番号: 7654321', '記号・番号: 12-7654321'])
def test_insurance_short_symbol(text):
    assert masked(text) == '［保険証の番号］'


def test_linux_hides_host_sockets(new_env):
    prepared = server.prepare_run('print(1)', [])
    command = server._linux_command(prepared, ['-c', 'pass'])
    assert any(command[i:i + 2] == ['--tmpfs', '/run'] for i in range(len(command) - 1))


def test_clean_auto_return_does_not_claim_human_approval(new_env):
    server.load_config()['confirm_when_clean'] = False
    p = new_env / 'automatic.txt'
    p.write_text('検出されない文書')
    text, asked = call(p, 'そのまま渡す')
    assert not asked and '確認者が許可' not in text and '設定により' in text

# ---- レビュー4：未承認情報・隔離・表処理の回帰 ----
@pytest.mark.parametrize('gap', ['\n', '\r', '\t', '\r\n'])
def test_account_heading_stays_in_same_cell(gap):
    assert '口座番号' not in kinds('口座番号' + gap + '1234567')


def test_mask_sheet_names_are_not_returned(new_env):
    import json
    p = new_env / 'book.xlsx'
    wb = openpyxl.Workbook()
    wb.active.title = '連絡先_a@example.test'
    wb.active.append(['値'])
    wb.active.append(['安全'])
    wb.create_sheet('個人名').append(['値'])
    wb.save(p)
    text, _ = call_tool('mask_file', {'path': str(p)})
    data = json.loads(text)
    assert set(data) == {'出力ファイル', '行数', '検出件数'}
    assert 'example.test' not in text and '個人名' not in text
    assert '.sheet1.masked.csv' in data['出力ファイル'][0]
    assert '.sheet2.masked.csv' in data['出力ファイル'][1]


@pytest.mark.parametrize('tool', ['profile_file', 'mask_file'])
def test_sparse_excel_rejected_before_iteration(new_env, monkeypatch, tool):
    p = new_env / 'sparse.xlsx'
    wb = openpyxl.Workbook()
    wb.active['A1'] = '値'
    wb.active['XFD1048576'] = '終端'
    wb.save(p)
    from openpyxl.worksheet._read_only import ReadOnlyWorksheet
    monkeypatch.setattr(ReadOnlyWorksheet, 'iter_rows', lambda *a, **k: pytest.fail('巨大範囲を走査'))
    text, asked = call_tool(tool, {'path': str(p)})
    assert not asked and '範囲' in text
    assert not list(new_env.glob('outputs/masked/*'))


def test_mask_uses_snapshot_even_when_source_changes(new_env, monkeypatch):
    import json
    from contextlib import contextmanager
    p = new_env / 'source.csv'
    p.write_text('氏名\n架空太郎\n')
    original = server._tables
    @contextmanager
    def changing(source):
        with original(source) as tables:
            yield tables
        p.write_text('名前\n架空太郎\n')
    monkeypatch.setattr(server, '_tables', changing)
    text, _ = call_tool('mask_file', {'path': str(p), 'mask_columns': ['氏名']})
    out = Path(json.loads(text)['出力ファイル'][0])
    assert '架空太郎' not in out.read_text(encoding='utf-8-sig')
    assert '［伏せた列］' in out.read_text(encoding='utf-8-sig')


def test_mask_replaces_output_symlink(new_env):
    import json
    p = new_env / 'source.csv'
    p.write_text('値\n123\n')
    text, _ = call_tool('mask_file', {'path': str(p)})
    out = Path(json.loads(text)['出力ファイル'][0])
    victim = new_env / 'victim.txt'
    victim.write_text('保持する内容')
    victim.chmod(0o640)
    out.unlink()
    out.symlink_to(victim)
    text, _ = call_tool('mask_file', {'path': str(p)})
    assert victim.read_text() == '保持する内容'
    assert victim.stat().st_mode & 0o777 == 0o640
    assert not out.is_symlink() and out.stat().st_mode & 0o777 == 0o600
    assert json.loads(text)['行数'] == 1


@pytest.mark.parametrize('tool', ['profile_file', 'mask_file'])
@pytest.mark.parametrize('length, succeeds', [(131073, True), (10000001, False)])
def test_csv_large_field_limit(new_env, tool, length, succeeds):
    p = new_env / 'wide.csv'
    p.write_text('値\n' + '!' * length + '\n')
    text, _ = call_tool(tool, {'path': str(p)})
    if succeeds:
        import json
        data = json.loads(text)
        assert (data['行数'] if tool == 'mask_file' else data['シート'][0]['行数']) == 1
    else:
        assert 'CSV' in text and 'セル' in text and '10000000' in text


@pytest.mark.parametrize('exit_code, timed_out, status', [(0, False, '成功'), (7, False, '失敗'), (0, True, '失敗')])
def test_run_notice_contains_only_status_and_id(new_env, exit_code, timed_out, status):
    import json
    folder = new_env / 'run'
    folder.mkdir()
    (folder / 'result.json').write_text(json.dumps({'終了コード': exit_code, '所要時間': 12.345, '時間切れ': timed_out}))
    (folder / '未承認の名前.txt').write_text('secret')
    assert json.loads(server._result_notice(folder, '20261129_' + 'a' * 12)) == {'状態': status, '結果ID': '20261129_' + 'a' * 12}


def test_show_result_confirms_metadata(new_env):
    import json
    folder = new_env / 'outputs' / 'runs' / ('20261129_' + 'c' * 12)
    folder.mkdir(parents=True)
    (folder / 'result.json').write_text(json.dumps({'終了コード': 7, '所要時間': 12.345, '時間切れ': False}))
    (folder / 'stdout.txt').write_text('本文')
    (folder / 'stderr.txt').write_text('')
    (folder / 'a@example.test.csv').write_bytes(b'12345')
    shown, asked = call_tool('show_result', {'result_id': folder.name})
    assert asked and '［メールアドレス］' in shown and 'example.test' not in shown
    assert all(s in shown for s in ['終了コード', '所要時間', '12.345', 'ファイル数', 'バイト数', '5'])
    blocked, _ = call_tool('show_result', {'result_id': folder.name}, '渡さない')
    assert '12.345' not in blocked and '本文' not in blocked and 'csv' not in blocked
    raw, _ = call_tool('show_result', {'result_id': folder.name}, 'そのまま渡す')
    assert 'a@example.test.csv' in raw


def firewall_json(python):
    return {'Profiles': [{'Name': n, 'Enabled': True} for n in ['Domain', 'Private', 'Public']],
            'Rules': [{'Enabled': 'True', 'Direction': 'Outbound', 'Action': 'Block', 'Profile': 'Any',
                       'Program': str(python), 'Package': 'Any', 'Service': 'Any',
                       'InterfaceType': 'Any', 'InterfaceAlias': ['Any'],
                       'LocalAddress': ['Any'], 'RemoteAddress': ['Any'], 'Protocol': 'Any',
                       'LocalPort': ['Any'], 'RemotePort': ['Any'], 'IcmpType': ['Any'],
                       'LocalUser': 'Any', 'RemoteUser': 'Any', 'RemoteMachine': 'Any'}]}


@pytest.mark.parametrize('field,value', [
    ('InterfaceType', 'Wireless'), ('InterfaceAlias', ['Ethernet']), ('Service', 'Dnscache'),
    ('LocalAddress', ['192.168.1.5']), ('RemoteAddress', ['1.1.1.1']), ('Protocol', 'TCP'),
    ('LocalPort', ['80']), ('RemotePort', ['443']), ('Profile', 'Domain, Private'),
    ('Package', 'S-1-15-2-123'), ('LocalUser', 'D:(A;;CC;;;WD)'), ('RemoteUser', 'someone'),
    ('RemoteMachine', 'machine'), ('IcmpType', ['8']), ('Enabled', 'False'),
    ('Direction', 'Inbound'), ('Action', 'Allow'), ('Program', 'C:\\other\\python.exe'),
    ('RemoteAddress', ['Any', '1.1.1.1']), ('Service', None),
])
def test_windows_rejects_scoped_rule_json(new_env, monkeypatch, field, value):
    import json
    import subprocess
    python = new_env / 'python.exe'
    python.touch()
    data = firewall_json(python)
    data['Rules'][0][field] = value
    monkeypatch.setattr(server.subprocess, 'run', lambda command, **kw: subprocess.CompletedProcess(command, 0, json.dumps(data), ''))
    with pytest.raises(server.GateError):
        server._windows_python({'windows_python': str(python)})


def test_windows_timeout_kills_process_tree(new_env, monkeypatch):
    import io
    import subprocess
    from types import SimpleNamespace
    class Process:
        pid = 4321
        stdout = io.BytesIO(b'')
        stderr = io.BytesIO(b'')
        returncode = 1
        def wait(self, timeout=None):
            if timeout is not None:
                raise subprocess.TimeoutExpired('python', timeout)
        def kill(self):
            pytest.fail('親だけを終了している')
    calls = []
    monkeypatch.setattr(server, 'os', SimpleNamespace(name='nt', open=server.os.open, fdopen=server.os.fdopen,
                                                     O_WRONLY=server.os.O_WRONLY, O_CREAT=server.os.O_CREAT, O_EXCL=server.os.O_EXCL))
    monkeypatch.setattr(server.subprocess, 'Popen', lambda *a, **kw: Process())
    monkeypatch.setattr(server.subprocess, 'run', lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0))
    result = server._capture_process(['python.exe'], new_env / 'capture', 0.1)
    assert result['時間切れ'] and calls == [['taskkill', '/T', '/F', '/PID', '4321']]


def test_linux_mounts_only_runtime_and_approved_files(new_env):
    p = new_env / 'input.csv'
    p.write_text('値\n1\n')
    prepared = server.prepare_run('print(1)', [str(p)])
    command = server._linux_command(prepared, ['-c', 'pass'])
    ro_sources = {command[i + 1] for i, v in enumerate(command) if v == '--ro-bind'}
    assert not ro_sources.intersection({'/', '/home', '/srv', '/mnt', str(new_env), str(ROOT), str(prepared.script.parent)})
    assert str(prepared.script) in ro_sources
    assert str(prepared.copies[0].parent) in ro_sources
    assert str(ROOT / 'runner.py') in ro_sources
    assert str(Path(sys.prefix)) in ro_sources
    assert '/usr' in ro_sources


def test_linux_real_minimal_runtime_and_tables(new_env):
    """openpyxl/CSVと標準ライブラリによる列選択・型変換・集計・保存を実隔離で確認。"""
    import json
    import platform
    import shutil
    import subprocess
    import textwrap
    if platform.system() != 'Linux' or not shutil.which('bwrap'):
        pytest.skip('Linuxのbwrapがありません')
    # 名前空間を起動できるかだけを独立して確認。exec失敗は起動成功を意味する。
    capability = subprocess.run(['bwrap', '--unshare-net', '--unshare-pid', '--', '/nonexistent-probe'],
                                capture_output=True, text=True, timeout=5)
    if any(reason in capability.stderr for reason in ('Operation not permitted', 'Permission denied', 'No permissions to', 'Creating new namespace failed')):
        pytest.skip('bwrapの名前空間を起動できません: ' + capability.stderr.strip())
    assert 'execvp /nonexistent-probe' in capability.stderr, capability.stderr
    csv_path = new_env / 'input.csv'
    csv_path.write_text('group,value\nA,2\nB,3\nA,4\n')
    xlsx_path = new_env / 'input.xlsx'
    wb = openpyxl.Workbook()
    wb.active.append(['group', 'value'])
    for row in [('A', 2), ('B', 3), ('A', 4)]:
        wb.active.append(row)
    wb.save(xlsx_path)
    secret = new_env / 'unapproved.txt'
    secret.write_text('許可外の兄弟ファイル')
    host_tmp = new_env / 'host-tmp.txt'
    host_tmp.write_text('ホストのtmp')
    code = textwrap.dedent(f'''
        import csv, json, statistics, sqlite3
        from collections import defaultdict
        from pathlib import Path
        import openpyxl
        assert not Path({str(secret)!r}).exists()
        assert not Path({str(csv_path)!r}).exists()
        assert not Path({str(host_tmp)!r}).exists()
        assert not Path({str(ROOT / 'server.py')!r}).exists()
        assert not Path({str(ROOT / 'tests')!r}).exists()
        for hidden in ['/srv', '/mnt']:
            assert not Path(hidden).exists()
        grouped = defaultdict(int)
        with open(INPUTS[0], newline='') as f:
            records = list(csv.DictReader(f))
        for r in records:
            grouped[r['group']] += int(r['value'])
        assert dict(grouped) == {{'A': 6, 'B': 3}}
        assert statistics.mean(int(r['value']) for r in records) == 3
        book = openpyxl.load_workbook(INPUTS[1], read_only=True, data_only=True)
        assert list(book.active.values)[1:] == [('A', 2), ('B', 3), ('A', 4)]
        book.close()
        # 拡張モジュールと一般的な表の集計も利用可能。
        with sqlite3.connect(':memory:') as db:
            db.execute('create table t (g text, v integer)')
            db.executemany('insert into t values (?, ?)', [(r['group'], int(r['value'])) for r in records])
            assert db.execute('select g, sum(v) from t group by g order by g').fetchall() == [('A', 6), ('B', 3)]
        for readonly in [*INPUTS, __file__, {str(ROOT / 'runner.py')!r}]:
            try:
                with open(readonly, 'ab'):
                    pass
            except OSError:
                pass
            else:
                raise AssertionError('読み取り専用のファイルへ書き込み可能')
        with open(Path(OUTPUT_DIR, 'summary.csv'), 'w', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(['group', 'sum'])
            writer.writerows(sorted(grouped.items()))
        Path('/tmp/ephemeral.txt').write_text('一時ファイル')
        print('表処理と隔離を確認')
    ''')
    server.load_config()['run_timeout_sec'] = 15
    text, _ = call_tool('run_script', {'code': code, 'inputs': [str(csv_path), str(xlsx_path)]}, 'そのまま渡す')
    data = json.loads(text)
    folder = new_env / 'outputs' / 'runs' / data['結果ID']
    assert data['状態'] == '成功', (folder / 'stderr.txt').read_text()
    assert (folder / 'summary.csv').read_text() == 'group,sum\nA,6\nB,3\n'
    assert (folder / 'stdout.txt').read_text().strip() == '表処理と隔離を確認'
    assert secret.read_text() == '許可外の兄弟ファイル'


@pytest.mark.parametrize('tool', ['profile_file', 'mask_file'])
def test_excel_cell_limit_is_total_of_all_sheets(new_env, monkeypatch, tool):
    p = new_env / 'sheets.xlsx'
    wb = openpyxl.Workbook()
    wb.active['A1'] = '値'
    wb.active['B3'] = '末尾'
    wb.create_sheet('別表')['B3'] = '末尾'
    wb.save(p)
    monkeypatch.setattr(server, 'MAX_CELLS', 10)
    text, asked = call_tool(tool, {'path': str(p)})
    assert not asked and '範囲' in text


@pytest.mark.parametrize('case', ['strings', 'scoped_and_valid', 'bad_json', 'missing_field', 'profile_disabled', 'profile_missing'])
def test_windows_firewall_json_variations(new_env, monkeypatch, case):
    import json
    import subprocess
    python = new_env / 'python.exe'
    python.touch()
    data = firewall_json(python)
    allowed = case in ('strings', 'scoped_and_valid')
    if case == 'strings':
        for p in data['Profiles']:
            p['Enabled'] = 'True'
        data['Rules'][0]['Program'] = str(python).upper()
    elif case == 'scoped_and_valid':
        data['Rules'].insert(0, {**data['Rules'][0], 'Service': 'Dnscache'})
    elif case == 'missing_field':
        del data['Rules'][0]['InterfaceAlias']
    elif case == 'profile_disabled':
        data['Profiles'][0]['Enabled'] = 'False'
    elif case == 'profile_missing':
        data['Profiles'].pop()
    raw = 'true' if case == 'bad_json' else json.dumps(data)
    monkeypatch.setattr(server.subprocess, 'run', lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, raw, ''))
    if allowed:
        assert server._windows_python({'windows_python': str(python)}) == python
    else:
        with pytest.raises(server.GateError):
            server._windows_python({'windows_python': str(python)})


def test_result_metadata_changes_require_fresh_confirmation(new_env):
    import json
    folder = new_env / 'outputs' / 'runs' / ('20261129_' + 'd' * 12)
    folder.mkdir(parents=True)
    (folder / 'result.json').write_text(json.dumps({'終了コード': 0, '所要時間': 1, '時間切れ': False}))
    (folder / 'stdout.txt').write_text('一定の本文')
    (folder / 'stderr.txt').write_text('')
    (folder / 'first.csv').touch()
    def change(params):
        p = folder / 'first.csv'
        if p.exists():
            p.rename(folder / 'second.csv')
    text, asked = call_tool('show_result', {'result_id': folder.name}, 'そのまま渡す', change)
    assert len(asked) == 2
    assert 'second.csv' in text and 'first.csv' not in text
    assert asked[0].message != asked[1].message


@pytest.mark.parametrize('tool', ['profile_file', 'mask_file'])
def test_excel_without_dimensions_is_not_scanned_unbounded(new_env, monkeypatch, tool):
    import re
    import zipfile
    p = new_env / 'no-dimension.xlsx'
    wb = openpyxl.Workbook()
    wb.active.append(['値'])
    wb.save(p)
    with zipfile.ZipFile(p) as z:
        members = {n: z.read(n) for n in z.namelist()}
    members['xl/worksheets/sheet1.xml'] = re.sub(rb'<dimension\b[^>]*/>', b'', members['xl/worksheets/sheet1.xml'])
    with zipfile.ZipFile(p, 'w') as z:
        for name, data in members.items():
            z.writestr(name, data)
    from openpyxl.worksheet._read_only import ReadOnlyWorksheet
    monkeypatch.setattr(ReadOnlyWorksheet, 'iter_rows', lambda *a, **k: pytest.fail('寸法不明の表を走査'))
    text, asked = call_tool(tool, {'path': str(p)})
    assert not asked and '寸法' in text


def test_show_result_rejects_excessive_file_list(new_env):
    import json
    folder = new_env / 'outputs' / 'runs' / ('20261129_' + 'e' * 12)
    folder.mkdir(parents=True)
    (folder / 'result.json').write_text(json.dumps({'終了コード': 0, '所要時間': 1, '時間切れ': False}))
    (folder / 'stdout.txt').write_text('未承認の本文')
    (folder / 'stderr.txt').write_text('')
    for i in range(1001):
        (folder / f'{i}.txt').touch()
    notice = json.loads(server._result_notice(folder, folder.name))
    assert set(notice) == {'状態', '結果ID'}
    text, asked = call_tool('show_result', {'result_id': folder.name})
    assert not asked and '上限' in text and '未承認の本文' not in text
