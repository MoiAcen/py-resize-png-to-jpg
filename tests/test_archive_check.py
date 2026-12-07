"""archive_check.py：壓縮包完整性檢查，壞的搬到失敗區。

重點：判得準（損毀 / 截斷 / CRC / 加密才算壞）、判不準的不搬（I/O 錯誤、不支援、沒 7-Zip）、
搬的時候不覆蓋不弄丟、好的檔案一個位元都不動、選單與命令列都接得上。
7-Zip 用假的 subprocess.run 取代（這樣不必真的裝 7-Zip，Windows / Linux 都能跑）。
"""
import hashlib
import subprocess
import sys
import zipfile
from pathlib import Path

from _harness import Checker, Sandbox, capture, feed_input, make_png_zip
import config


def md5(path):
    return hashlib.md5(Path(path).read_bytes()).hexdigest()


def stored_zip(path, payload, name='data.bin'):
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_STORED) as zf:
        zf.writestr(name, payload)
    return Path(path)


def patch_u16(path, local_off, central_delta, value_or_fn):
    """直接改 zip 檔頭裡的 16 位元欄位（本地檔頭與中央目錄各一份）。"""
    raw = bytearray(Path(path).read_bytes())
    cen = raw.find(b'PK\x01\x02')
    for off in (local_off, cen + central_delta):
        cur = int.from_bytes(raw[off:off + 2], 'little')
        new = value_or_fn(cur) if callable(value_or_fn) else value_or_fn
        raw[off:off + 2] = new.to_bytes(2, 'little')
    Path(path).write_bytes(bytes(raw))


class FakeSevenZip:
    """取代 subprocess.run：依壓縮包檔名決定 7-Zip 的結束代碼與輸出。"""

    def __init__(self):
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append((list(cmd), kwargs))
        target = str(cmd[-1]).lower()
        if 'timeout' in target:
            raise subprocess.TimeoutExpired(cmd, 1)
        if 'nolaunch' in target:
            raise OSError('cannot launch')
        if 'pw' in target:
            return subprocess.CompletedProcess(cmd, 2, '', 'ERROR: Wrong password : x')
        if 'sevenbad' in target or 'broken' in target:
            return subprocess.CompletedProcess(cmd, 2, '', 'ERROR: Data Error : x\n')
        if 'warn' in target:
            return subprocess.CompletedProcess(cmd, 1, 'Warning: data after end', '')
        return subprocess.CompletedProcess(cmd, 0, 'Everything is Ok', '')


def main():
    c = Checker('壓縮包完整性檢查')
    with Sandbox() as sb:
        import archive_check as ac
        import common_utils as cu
        import moveToResize as mv
        sb.sync(ac, cu, mv)

        def build_library(root):
            """一個小收藏庫：好的、各種壞法的、巢狀資料夾、不相關的檔案。"""
            root = Path(root)
            (root / 'sub' / 'deep').mkdir(parents=True)
            good1 = make_png_zip(root / 'good_one.zip', seed=1, count=2)
            good2 = make_png_zip(root / 'sub' / 'good_two.zip', seed=5)
            data = make_png_zip(root / 'tmp_src.zip', seed=9, count=3).read_bytes()
            (root / 'tmp_src.zip').unlink()
            (root / 'truncated.zip').write_bytes(data[:int(len(data) * 0.6)])
            (root / 'garbage.zip').write_bytes(b'this is not a zip file' * 50)
            (root / 'empty.zip').write_bytes(b'')
            crc = stored_zip(root / 'sub' / 'crc_bad.zip', bytes(range(256)) * 20)
            raw = bytearray(crc.read_bytes())
            raw[30 + len('data.bin') + 100] ^= 0xFF          # 資料區中間翻一個位元組：結構完好、CRC 不符
            crc.write_bytes(bytes(raw))
            enc = stored_zip(root / 'sub' / 'deep' / 'locked_pw.zip', b'secret' * 100)
            patch_u16(enc, 6, 8, lambda v: v | 1)              # flag bit 0 = 加密
            (root / 'notes.txt').write_text('not an archive')
            (root / 'photo.png').write_bytes(b'png?')
            return {'good': [good1, good2]}

        # ---------- 1. 單檔判定 ----------
        c.section('單檔判定：只有「確定壞了」才算壞')
        lib = sb.root / 'lib1'
        lib.mkdir()
        build_library(lib)
        none7z = None
        cases = {
            'good_one.zip': 'ok', 'sub/good_two.zip': 'ok', 'truncated.zip': 'bad',
            'garbage.zip': 'bad', 'empty.zip': 'bad', 'sub/crc_bad.zip': 'bad',
            'sub/deep/locked_pw.zip': 'bad',
        }
        got = {}
        for rel, want in cases.items():
            st, why = ac.check_archive(lib / rel, deep=True, seven_zip=none7z)
            got[rel] = (st, why)
            c.check(st == want, f"{rel}: {st}（預期 {want}）{('｜' + why) if why else ''}")
        c.check('CRC' in got['sub/crc_bad.zip'][1], 'CRC 損毀的說明裡有點出 CRC')
        c.check('密碼' in got['sub/deep/locked_pw.zip'][1], '加密包的說明是「需要密碼」')
        c.check('截斷' in got['truncated.zip'][1] or '損毀' in got['truncated.zip'][1], '截斷的說明有點出結構問題')

        c.section('快速模式 vs 完整模式')
        st, _ = ac.check_archive(lib / 'sub' / 'crc_bad.zip', deep=False, seven_zip=none7z)
        c.check(st == 'ok', '快速模式只看結構：CRC 壞的抓不到（這是它的限制，選單上有說明）')
        st, _ = ac.check_archive(lib / 'truncated.zip', deep=False, seven_zip=none7z)
        c.check(st == 'bad', '快速模式抓得到被截斷的包')
        st, _ = ac.check_archive(lib / 'garbage.zip', deep=False, seven_zip=none7z)
        c.check(st == 'bad', '快速模式抓得到根本不是 zip 的檔案')

        c.section('不該搬的：I/O 錯誤、不支援、沒有 7-Zip')
        real_zipfile = ac.zipfile.ZipFile

        def flaky(path, *a, **k):
            if 'locked' in str(path):
                raise PermissionError(13, 'Permission denied')
            return real_zipfile(path, *a, **k)
        ac.zipfile.ZipFile = flaky
        try:
            st, why = ac.check_archive(lib / 'good_one.zip', deep=True, seven_zip=none7z)
            c.check(st == 'ok', '一般檔案不受影響')
            locked = lib / 'locked.zip'
            locked.write_bytes(real_zipfile and (lib / 'good_one.zip').read_bytes())
            st, why = ac.check_archive(locked, deep=True, seven_zip=none7z)
        finally:
            ac.zipfile.ZipFile = real_zipfile
        c.check(st == 'unreadable' and 'I/O' in why, f'讀檔發生 I/O 錯誤 → unreadable（不是 bad）：{why}')

        unsupported = stored_zip(lib / 'weird.zip', b'x' * 500)
        patch_u16(unsupported, 8, 10, 9)                      # compression method 9 = Deflate64，Python 不支援
        st, why = ac.check_archive(unsupported, deep=True, seven_zip=none7z)
        c.check(st == 'unsure', f'Python 不支援的壓縮方式又沒有 7-Zip → unsure（不是 bad）：{why}')
        st, why = ac.check_archive(lib / 'a.rar', deep=True, seven_zip=none7z)
        c.check(st == 'skipped', '沒有 7-Zip 時 rar 直接跳過，不當成壞檔')

        # ---------- 2. 7-Zip 複查 ----------
        c.section('7-Zip：與 resize 同一套標準（兩邊都判壞才算壞）')
        fake = FakeSevenZip()
        real_run = ac.subprocess.run
        ac.subprocess.run = fake
        try:
            exe = 'FAKE7Z'
            st, _ = ac.check_archive(unsupported, deep=True, seven_zip=exe)
            c.check(st == 'ok', 'Python 不支援、7-Zip 能開 → ok（不誤判成壞檔）')
            ok_zip = lib / 'good_one.zip'
            n_before = len(fake.calls)
            st, _ = ac.check_archive(ok_zip, deep=True, seven_zip=exe)
            c.check(st == 'ok' and len(fake.calls) == n_before, '好的 zip 只用 Python 檢查，不會多叫 7-Zip')

            sevenbad = lib / 'sevenbad.zip'
            sevenbad.write_bytes(b'junk' * 100)
            st, why = ac.check_archive(sevenbad, deep=True, seven_zip=exe)
            c.check(st == 'bad' and '7-Zip' in why, f'Python 與 7-Zip 都判壞 → bad，說明兩邊都有：{why[:60]}…')

            rescued = lib / 'rescued.zip'
            rescued.write_bytes(b'junk' * 100)
            st, why = ac.check_archive(rescued, deep=True, seven_zip=exe)
            c.check(st == 'ok', 'Python 判壞但 7-Zip 說可以（結束代碼 0）→ 以 7-Zip 為準，算好的')

            warn = lib / 'warn.zip'
            warn.write_bytes(b'junk' * 100)
            st, _ = ac.check_archive(warn, deep=True, seven_zip=exe)
            c.check(st == 'ok', '7-Zip 結束代碼 1（非致命警告）視為可用')

            to = lib / 'timeout.zip'
            to.write_bytes(b'junk' * 100)
            st, why = ac.check_archive(to, deep=True, seven_zip=exe)
            c.check(st == 'bad' and '7-Zip' not in why.split('；')[0], '7-Zip 逾時：以 Python 的判斷為準（壞）')
            tn = lib / 'unsure_timeout.zip'
            tn.write_bytes(b'')
            patch_target = stored_zip(lib / 'timeout_unsupported.zip', b'x' * 400)
            patch_u16(patch_target, 8, 10, 9)
            st, why = ac.check_archive(patch_target, deep=True, seven_zip=exe)
            c.check(st == 'unsure' and '超過' in why, f'Python 不能判斷、7-Zip 又逾時 → unsure：{why}')

            nl = lib / 'nolaunch.zip'
            nl.write_bytes(b'junk' * 100)
            st, _ = ac.check_archive(nl, deep=True, seven_zip=exe)
            c.check(st == 'bad', '7-Zip 叫不起來：不影響 Python 已經確定的壞檔判斷')

            rar_ok = lib / 'fine.rar'
            rar_ok.write_bytes(b'x')
            rar_bad = lib / 'broken.rar'
            rar_bad.write_bytes(b'x')
            rar_pw = lib / 'pw.7z'
            rar_pw.write_bytes(b'x')
            c.check(ac.check_archive(rar_ok, deep=True, seven_zip=exe)[0] == 'ok', 'rar 交給 7-Zip：結束代碼 0 → ok')
            st, why = ac.check_archive(rar_bad, deep=True, seven_zip=exe)
            c.check(st == 'bad' and '代碼 2' in why, f'rar 交給 7-Zip：致命錯誤 → bad：{why}')
            st, why = ac.check_archive(rar_pw, deep=True, seven_zip=exe)
            c.check(st == 'bad' and '密碼' in why, '7z 加密 → bad，說明是需要密碼')

            fake.calls.clear()
            ac.check_archive(rar_ok, deep=True, seven_zip=exe)
            ac.check_archive(rar_ok, deep=False, seven_zip=exe)
            cmd_deep, kw_deep = fake.calls[0]
            cmd_quick, _ = fake.calls[1]
            c.check(cmd_deep[1] == 't' and cmd_quick[1] == 'l', '完整模式用 7z t 校驗、快速模式用 7z l 只讀結構')
            c.check('--' in cmd_deep and cmd_deep[-1] == str(rar_ok), '檔名放在 `--` 之後（- 開頭的檔名不會被當成參數）')
            c.check(kw_deep.get('stdin') == subprocess.DEVNULL, 'stdin 接 DEVNULL（遇到加密檔不會卡在等密碼）')
        finally:
            ac.subprocess.run = real_run

        # ---------- 3. 掃描範圍 ----------
        c.section('掃描範圍：只掃壓縮包，排除失敗區與暫存檔')
        lib2 = sb.root / 'lib2'
        (lib2 / 'failed_inside').mkdir(parents=True)
        (lib2 / 'a').mkdir()
        make_png_zip(lib2 / 'a' / 'one.zip', seed=1)
        make_png_zip(lib2 / 'two.ZIP', seed=2)
        (lib2 / 'three.rar').write_bytes(b'x')
        (lib2 / 'four.7z').write_bytes(b'x')
        (lib2 / 'x_temp_processing.zip').write_bytes(b'x')
        (lib2 / 'readme.txt').write_text('x')
        make_png_zip(lib2 / 'failed_inside' / 'old_bad.zip', seed=3)
        found = sorted(p.name for p in ac.find_archives(lib2, lib2 / 'failed_inside'))
        c.check(found == ['four.7z', 'one.zip', 'three.rar', 'two.ZIP'], f'掃到的檔案: {found}')
        found2 = sorted(p.name for p in ac.find_archives(lib2, None))
        c.check('old_bad.zip' in found2, '沒指定失敗區時，失敗區裡的檔案會被掃到（對照組）')

        # ---------- 4. 整個收藏庫：搬移 ----------
        c.section('整個收藏庫：壞的搬到失敗區，好的不動')
        lib3 = sb.root / 'lib3'
        lib3.mkdir()
        goods = build_library(lib3)['good']
        good_md5 = {p: md5(p) for p in goods}
        fdir = sb.root / 'fail_here'
        asked = []
        out, res = capture(ac.check_library, lib3, True, lambda n: asked.append(n) or True,
                           False, None, fdir)
        c.check(res is not None and res['counts']['bad'] == 5 and res['counts']['ok'] == 2,
                f"5 個壞、2 個好: {res['counts'] if res else None}")
        c.check(asked == [5], f'搬移前有詢問，並且數字正確: {asked}')
        moved_names = sorted(dst.name for _s, dst in res['moved'])
        c.check(moved_names == ['crc_bad.zip', 'empty.zip', 'garbage.zip', 'locked_pw.zip', 'truncated.zip'],
                f'搬了 {len(moved_names)} 個: {moved_names}')
        c.check(sorted(p.name for p in fdir.glob('*.zip')) == sorted(moved_names), '失敗區裡有這些壓縮包')
        c.check(all((fdir / (n + '.txt')).exists() for n in moved_names), '每個壞包旁邊都有同名 .txt')
        reason = (fdir / 'crc_bad.zip.txt').read_text(encoding='utf-8')
        c.check('CRC' in reason and '原路徑' in reason, '說明檔記了原因與原路徑')
        c.check(all(not (lib3 / r).exists() for r in ('truncated.zip', 'garbage.zip', 'empty.zip',
                                                      'sub/crc_bad.zip', 'sub/deep/locked_pw.zip')),
                '壞包已經不在來源庫了')
        c.check({p: md5(p) for p in goods} == good_md5, '好的壓縮包一個位元都沒動')
        c.check((lib3 / 'notes.txt').exists() and (lib3 / 'photo.png').exists(), '非壓縮包原封不動')
        c.check('排行榜快取不會自動更新' in out, '搬完提醒排行榜要重新分析才會更新')

        out, res2 = capture(ac.check_library, lib3, True, None, False, None, fdir)
        c.check(res2['counts']['bad'] == 0 and '沒有發現有問題' in out, '再跑一次：乾淨了')

        c.section('同名不覆蓋、失敗區在來源底下也不會重複檢查')
        lib4 = sb.root / 'lib4'
        (lib4 / 'x').mkdir(parents=True)
        (lib4 / 'y').mkdir()
        (lib4 / 'x' / 'dup.zip').write_bytes(b'bad one' * 20)
        (lib4 / 'y' / 'dup.zip').write_bytes(b'bad two' * 20)
        inner_fail = lib4 / '_failed'
        out, res = capture(ac.check_library, lib4, True, None, False, None, inner_fail)
        names = sorted(p.name for p in inner_fail.glob('*.zip'))
        c.check(names == ['dup (1).zip', 'dup.zip'], f'同名兩個都保留，第二個加序號: {names}')
        contents = sorted((inner_fail / n).read_bytes() for n in names)
        c.check(contents == sorted([b'bad one' * 20, b'bad two' * 20]), '兩份內容都沒被覆蓋')
        out, res = capture(ac.check_library, lib4, True, None, False, None, inner_fail)
        c.check(res['total'] == 0, '失敗區就在來源底下時，再跑一次不會把它們重新檢查、重新搬')

        c.section('預覽、取消、搬移失敗')
        lib5 = sb.root / 'lib5'
        lib5.mkdir()
        (lib5 / 'bad.zip').write_bytes(b'junk' * 30)
        make_png_zip(lib5 / 'good.zip', seed=3)
        out, res = capture(ac.check_library, lib5, True, None, True, None, sb.root / 'f5')
        c.check((lib5 / 'bad.zip').exists() and res['moved'] == [] and '預覽' in out, '預覽模式不搬任何東西')
        out, res = capture(ac.check_library, lib5, True, lambda n: False, False, None, sb.root / 'f5')
        c.check((lib5 / 'bad.zip').exists() and res['moved'] == [] and '已取消' in out, '回答 n 就不搬')
        blocker = sb.root / 'f_is_a_file'
        blocker.write_text('x')
        out, res = capture(ac.check_library, lib5, True, None, False, None, blocker / 'sub')
        c.check((lib5 / 'bad.zip').exists() and res['errors'] and '失敗區' in out,
                '失敗區建不起來：原檔留在原地、錯誤有回報，不會弄丟檔案')
        out, res = capture(ac.check_library, sb.root / 'nope', True)
        c.check(res is None and '不存在' in out, '來源目錄不存在 → 說明並回傳 None')
        empty = sb.root / 'empty_lib'
        empty.mkdir()
        out, res = capture(ac.check_library, empty, True)
        c.check(res['total'] == 0 and '沒有壓縮包' in out, '空資料夾 → 說明')

        c.section('批次執行：順序、例外、進度、中斷')
        files = [lib5 / 'bad.zip', lib5 / 'good.zip']
        rows = ac.run_check(files, True, workers=2, seven_zip=None, progress=lambda *_: None)
        c.check([r['path'] for r in rows] == files, '結果依輸入順序排列（不受併發完成順序影響）')
        c.check([r['status'] for r in rows] == ['bad', 'ok'], '壞的與好的各自判對')
        orig = ac.check_archive

        def boom(path, deep, seven_zip):
            if 'bad' in str(path):
                raise RuntimeError('unexpected')
            return orig(path, deep, seven_zip)
        ac.check_archive = boom
        try:
            rows = ac.run_check(files, True, workers=2, seven_zip=None, progress=lambda *_: None)
        finally:
            ac.check_archive = orig
        c.check(rows[0]['status'] == 'unsure' and '例外' in rows[0]['reason'],
                '檢查本身出意外：記成 unsure，不當成壞檔、也不拖垮整批')
        many = []
        for i in range(5):
            f = lib5 / f'm{i}.zip'
            make_png_zip(f, seed=i)
            many.append(f)
        lines = []
        old_every = ac.PROGRESS_EVERY
        ac.PROGRESS_EVERY = 2
        try:
            ac.run_check(many, False, workers=2, seven_zip=None, progress=lines.append)
        finally:
            ac.PROGRESS_EVERY = old_every
        c.check(any('已檢查 2 / 5' in ln for ln in lines) and any('已檢查 4 / 5' in ln for ln in lines),
                '每隔 PROGRESS_EVERY 個印一次進度')
        c.check(ac.run_check([], True, seven_zip=None) == [], '空清單不出錯')

        c.section('併發數：由 config.ARCHIVE_CHECK_WORKERS 設定，預設 8')
        c.check(config.ARCHIVE_CHECK_WORKERS == 8, f'config 預設值是 8（實際 {config.ARCHIVE_CHECK_WORKERS}）')
        seen = []
        RealPool = ac.ThreadPoolExecutor

        class SpyPool(RealPool):
            def __init__(self, max_workers=None, *a, **k):
                seen.append(max_workers)
                super().__init__(max_workers=max_workers, *a, **k)
        ac.ThreadPoolExecutor = SpyPool
        old_workers = ac.ARCHIVE_CHECK_WORKERS
        try:
            ac.run_check(many, False, seven_zip=None, progress=lambda *_: None)
            ac.ARCHIVE_CHECK_WORKERS = 3
            ac.run_check(many, False, seven_zip=None, progress=lambda *_: None)
            ac.run_check(many, False, workers=2, seven_zip=None, progress=lambda *_: None)
            ac.ARCHIVE_CHECK_WORKERS = 0
            ac.run_check(many, False, seven_zip=None, progress=lambda *_: None)
        finally:
            ac.ThreadPoolExecutor = RealPool
            ac.ARCHIVE_CHECK_WORKERS = old_workers
        c.check(seen == [old_workers, 3, 2, 1],
                f'沒指定時用 config 的值、指定了以指定為準、設成 0 也至少 1 個: {seen}')

        # ---------- 5. 命令列 ----------
        c.section('命令列 archive_check.py')
        lib6 = sb.root / 'lib6'
        lib6.mkdir()
        (lib6 / 'bad.zip').write_bytes(b'junk' * 30)
        make_png_zip(lib6 / 'good.zip', seed=3)
        config.FAILED_DIR = str(sb.root / 'f6')
        sb.sync(ac, cu, mv)
        out, rc = capture(ac.main, ['--src', str(lib6), '--dry-run'])
        c.check(rc == 0 and (lib6 / 'bad.zip').exists(), '--dry-run 不搬')
        feed_input(ac, ['n'])
        out, rc = capture(ac.main, ['--src', str(lib6)])
        c.check(rc == 0 and (lib6 / 'bad.zip').exists(), '預設會詢問，回答 n 不搬')
        out, rc = capture(ac.main, ['--src', str(lib6), '--yes', '--workers', '2'])
        c.check(rc == 0 and not (lib6 / 'bad.zip').exists() and (sb.root / 'f6' / 'bad.zip').exists(),
                '--yes 不詢問直接搬')
        out, rc = capture(ac.main, ['--src', str(sb.root / 'nope')])
        c.check(rc == 1, '來源不存在 → 結束代碼 1')
        (lib6 / 'crc.zip').write_bytes(b'')
        stored = stored_zip(lib6 / 'crc2.zip', bytes(range(256)) * 20)
        raw = bytearray(stored.read_bytes())
        raw[30 + len('data.bin') + 50] ^= 0xFF
        stored.write_bytes(bytes(raw))
        out, rc = capture(ac.main, ['--src', str(lib6), '--yes', '--quick'])
        c.check((lib6 / 'crc2.zip').exists() and not (lib6 / 'crc.zip').exists(),
                '--quick：結構壞的搬走、只有內容壞的留下（快速模式的限制）')

        # ---------- 6. 選單 ----------
        c.section('搬移工具選單 [V]')
        out, _ = capture(mv.print_menu, [])
        c.check('[V] 檢查所有壓縮包完整性' in out and '失敗區' in out, '選單上有 [V]，並說明壞的搬到失敗區')
        lib7 = sb.root / 'lib7'
        lib7.mkdir()
        (lib7 / 'bad.zip').write_bytes(b'junk' * 30)
        make_png_zip(lib7 / 'good.zip', seed=3)
        config.FAILED_DIR = str(sb.root / 'f7')
        sb.sync(ac, cu, mv)

        feed_input(mv, ['Q'])
        out, res = capture(mv.run_archive_check_menu, lib7)
        c.check(res is None and '已取消' in out and (lib7 / 'bad.zip').exists(), '[Q] 取消：什麼都不做')
        feed_input(mv, ['zzz'])
        out, res = capture(mv.run_archive_check_menu, lib7)
        c.check(res is None and '輸入無效' in out and (lib7 / 'bad.zip').exists(), '輸入無效：什麼都不做')
        feed_input(mv, ['P'])
        out, res = capture(mv.run_archive_check_menu, lib7)
        c.check(res['counts']['bad'] == 1 and (lib7 / 'bad.zip').exists() and '預覽' in out,
                '[P] 只預覽：找得到壞包、但不搬')
        feed_input(mv, ['', 'n'])
        out, res = capture(mv.run_archive_check_menu, lib7)
        c.check(res['counts']['bad'] == 1 and (lib7 / 'bad.zip').exists() and '已取消' in out,
                'Enter 完整檢查 → 詢問時回答 n：不搬')
        feed_input(mv, ['K', ''])
        out, res = capture(mv.run_archive_check_menu, lib7)
        c.check(len(res['moved']) == 1 and not (lib7 / 'bad.zip').exists()
                and (sb.root / 'f7' / 'bad.zip').exists() and (lib7 / 'good.zip').exists(),
                '[K] 快速檢查 → 詢問時直接 Enter（預設 Y）：壞的搬走、好的還在')
        empty2 = sb.root / 'empty2'
        empty2.mkdir()
        feed_input(mv, [''])
        out, res = capture(mv.run_archive_check_menu, empty2)
        c.check(res is None and '沒有壓縮包' in out, '沒有壓縮包時說明，不白跑')

        calls = []
        real_menu = mv.run_archive_check_menu
        mv.run_archive_check_menu = lambda src: calls.append(src)
        try:
            config.SOURCE_DIR = str(lib7)
            sb.sync(ac, cu, mv)
            feed_input(mv, ['v', 'Q'])               # 小寫也要認得
            out, _ = capture(mv.main)
        finally:
            mv.run_archive_check_menu = real_menu
        c.check(len(calls) == 1 and Path(calls[0]) == lib7.resolve(), '主選單輸入 V（大小寫皆可）會進入檢查功能，帶入來源資料夾')

    return c.finish()


if __name__ == '__main__':
    sys.exit(main())
