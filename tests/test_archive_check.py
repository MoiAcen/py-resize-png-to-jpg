"""archive_check.py：壓縮包完整性檢查，壞的搬到失敗區。

重點：判得準（損毀 / 截斷 / CRC / 加密才算壞）、判不準的不搬（I/O 錯誤、不支援、沒 7-Zip）、
搬的時候不覆蓋不弄丟、好的檔案一個位元都不動、選單與命令列都接得上。
7-Zip 用假的 subprocess.run 取代（這樣不必真的裝 7-Zip，Windows / Linux 都能跑）。
"""
import hashlib
import os
import pickle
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
        import resize
        sb.sync(ac, cu, mv, resize)

        def set_failed(path):
            """失敗區改指到某個資料夾（config 與用到它的模組一起換）。"""
            config.FAILED_DIR = str(path)
            sb.sync(ac, cu, mv, resize)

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
        c.check('encrypted' in got['sub/deep/locked_pw.zip'][1] or 'password' in got['sub/deep/locked_pw.zip'][1],
                '加密包的說明點出 encrypted / password')
        c.check('BadZipFile' in got['truncated.zip'][1], '截斷的說明點出 BadZipFile')

        c.section('與 resize 相同的兩種失敗狀態：整包打不開 / 整包可開但內容物壞掉')
        k = {rel: ac.inspect_archive(lib / rel, deep=True, seven_zip=none7z) for rel in cases}
        c.check(k['truncated.zip']['kind'] == 'unopenable' and k['garbage.zip']['kind'] == 'unopenable'
                and k['empty.zip']['kind'] == 'unopenable', '截斷 / 亂碼 / 空檔 → unopenable（整包打不開，沒有逐成員明細）')
        c.check(k['sub/crc_bad.zip']['kind'] == 'partial' and k['sub/deep/locked_pw.zip']['kind'] == 'partial',
                'CRC 壞、加密 → partial（整包可開、內容物壞）')
        c.check([m[0] for m in k['sub/crc_bad.zip']['members']] == ['data.bin'], 'partial 附逐成員明細（壞的是 data.bin）')
        c.check(k['good_one.zip']['kind'] is None and k['good_one.zip']['members'] == [], '好的沒有失敗明細')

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
            c.check(st == 'bad' and '7-Zip' in why, f'Python 與 7-Zip 都判壞 → bad，說明裡帶有 7-Zip 的複查結果：{why[:60]}…')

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
            c.check(st == 'bad' and '7-Zip' not in why, '7-Zip 逾時：以 Python 的判斷為準（壞）')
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
            c.check(st == 'bad' and 'Data Error' in why, f'rar 交給 7-Zip：致命錯誤 → bad，說明帶出 7-Zip 回報的原因：{why}')
            rb = ac.inspect_archive(rar_bad, deep=True, seven_zip=exe)
            c.check(rb['kind'] == 'partial' and rb['members'] == [('x', 'Data Error')],
                    '7-Zip 的「ERROR: 原因 : 檔名」會被解析成逐成員明細')
            qb = ac.inspect_archive(rar_bad, deep=False, seven_zip=exe)
            c.check(qb['kind'] == 'unopenable', '快速模式（7z l）失敗 → unopenable')
            st, why = ac.check_archive(rar_pw, deep=True, seven_zip=exe)
            c.check(st == 'bad' and 'password' in why.lower(), '7z 加密 → bad，說明帶出 Wrong password')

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
        set_failed(fdir)
        asked = []
        out, res = capture(ac.check_library, lib3, True, lambda n: asked.append(n) or True, False, None)
        c.check(res is not None and res['counts']['bad'] == 5 and res['counts']['ok'] == 2,
                f"5 個壞、2 個好: {res['counts'] if res else None}")
        c.check(asked == [5], f'搬移前有詢問，並且數字正確: {asked}')
        moved_names = sorted(dst.name for _s, dst in res['moved'])
        c.check(moved_names == ['crc_bad.zip', 'empty.zip', 'garbage.zip', 'locked_pw.zip', 'truncated.zip'],
                f'搬了 {len(moved_names)} 個: {moved_names}')
        c.check(sorted(p.name for p in fdir.glob('*.zip')) == sorted(moved_names), '失敗區裡有這些壓縮包')
        c.check(all((fdir / (n + '.txt')).exists() for n in moved_names), '每個壞包旁邊都有同名 .txt log')
        log = (fdir / 'crc_bad.zip.txt').read_text(encoding='utf-8')
        c.check('解壓失敗內容物清單' in log and '[失敗] data.bin' in log and 'CRC' in log,
                'partial 的 log 與 resize 原本的格式一樣：標題、逐成員明細、原因')
        log2 = (fdir / 'truncated.zip.txt').read_text(encoding='utf-8')
        c.check('(整個壓縮檔)' in log2 and 'BadZipFile' in log2,
                'unopenable 也有 log（resize 原本沒寫，這裡補上）：記整包打不開與原因')
        c.check(all(not (lib3 / r).exists() for r in ('truncated.zip', 'garbage.zip', 'empty.zip',
                                                      'sub/crc_bad.zip', 'sub/deep/locked_pw.zip')),
                '壞包已經不在來源庫了')
        c.check({p: md5(p) for p in goods} == good_md5, '好的壓縮包一個位元都沒動')
        c.check((lib3 / 'notes.txt').exists() and (lib3 / 'photo.png').exists(), '非壓縮包原封不動')
        c.check('排行榜快取不會自動更新' in out, '搬完提醒排行榜要重新分析才會更新')

        out, res2 = capture(ac.check_library, lib3, True, None, False, None)
        c.check(res2['counts']['bad'] == 0 and '沒有發現有問題' in out, '再跑一次：乾淨了')

        c.section('順序：先搬、搬完才寫 log；用的是 resize 原本那組函式')
        lib_o = sb.root / 'lib_order'
        lib_o.mkdir()
        (lib_o / 'ord.zip').write_bytes(b'junk' * 30)
        set_failed(sb.root / 'f_order')
        events = []
        real_move, real_log = resize.move_to_failed_dir, resize.write_failed_report

        def spy_move(path):
            dst = real_move(path)
            events.append(('move', Path(path).exists(), Path(dst).exists() if dst else None))
            return dst

        def spy_log(dst, members, err):
            events.append(('log', Path(dst).exists(), [m[0] for m in members]))
            return real_log(dst, members, err)
        resize.move_to_failed_dir, resize.write_failed_report = spy_move, spy_log
        try:
            capture(ac.check_library, lib_o, True, None, False, None)
        finally:
            resize.move_to_failed_dir, resize.write_failed_report = real_move, real_log
        c.check([e[0] for e in events] == ['move', 'log'], f'先 move 再 log: {[e[0] for e in events]}')
        c.check(events[0][1] is False and events[0][2] is True, '搬完：原檔不在了、失敗區裡有了')
        c.check(events[1][1] is True, '寫 log 的時候，壓縮包已經在失敗區裡（log 是搬完之後才生成）')
        c.check((sb.root / 'f_order' / 'ord.zip.txt').exists(), 'log 檔名與搬進去之後的壓縮包同名')

        c.section('搬之前檢查重覆：壓縮包與 log 的名字都不能撞，也不能覆蓋')
        lib4 = sb.root / 'lib4'
        (lib4 / 'x').mkdir(parents=True)
        (lib4 / 'y').mkdir()
        (lib4 / 'x' / 'dup.zip').write_bytes(b'bad one' * 20)
        (lib4 / 'y' / 'dup.zip').write_bytes(b'bad two' * 20)
        inner_fail = lib4 / '_failed'
        set_failed(inner_fail)
        out, res = capture(ac.check_library, lib4, True, None, False, None)
        names = sorted(p.name for p in inner_fail.glob('*.zip'))
        c.check(names == ['dup (1).zip', 'dup.zip'], f'同名兩個都保留，第二個加序號: {names}')
        contents = sorted((inner_fail / n).read_bytes() for n in names)
        c.check(contents == sorted([b'bad one' * 20, b'bad two' * 20]), '兩份內容都沒被覆蓋')
        c.check(sorted(p.name for p in inner_fail.glob('*.txt')) == ['dup (1).zip.txt', 'dup.zip.txt'],
                '兩個壓縮包各有自己的 log，沒有互相蓋掉')
        out, res = capture(ac.check_library, lib4, True, None, False, None)
        c.check(res['total'] == 0, '失敗區就在來源底下時，再跑一次不會把它們重新檢查、重新搬')

        lib_l = sb.root / 'lib_logclash'
        lib_l.mkdir()
        f_l = sb.root / 'f_logclash'
        f_l.mkdir()
        (f_l / 'old.zip.txt').write_text('舊的 log，對應的壓縮包早就被人搬走了', encoding='utf-8')
        (f_l / 'keep.zip').write_bytes(b'already here')
        (f_l / 'keep.zip.txt').write_text('keep 的 log', encoding='utf-8')
        (lib_l / 'old.zip').write_bytes(b'junk' * 30)
        (lib_l / 'keep.zip').write_bytes(b'junk2' * 30)
        set_failed(f_l)
        out, res = capture(ac.check_library, lib_l, True, None, False, None)
        c.check((f_l / 'old.zip.txt').read_text(encoding='utf-8').startswith('舊的 log'),
                '失敗區裡只剩舊 log、沒有同名壓縮包：舊 log 不會被新的蓋掉')
        c.check(not (f_l / 'old.zip').exists() and (f_l / 'old (1).zip').exists() and (f_l / 'old (1).zip.txt').exists(),
                '新搬來的改叫 old (1).zip，並配上自己的 log')
        c.check((f_l / 'keep.zip').read_bytes() == b'already here'
                and (f_l / 'keep.zip.txt').read_text(encoding='utf-8') == 'keep 的 log',
                '失敗區已有同名壓縮包：原本那份與它的 log 都沒動')
        c.check((f_l / 'keep (1).zip').exists() and (f_l / 'keep (1).zip.txt').exists(), '新的那份加序號並有自己的 log')
        direct = sb.root / 'direct.zip'
        direct.write_bytes(b'junk')
        (f_l / 'direct.zip.txt').write_text('孤兒 log', encoding='utf-8')
        dst = resize.move_to_failed_dir(direct)
        c.check(dst is not None and Path(dst).name == 'direct (1).zip',
                'resize 自己解壓失敗時走的 move_to_failed_dir 也有同樣的保護')

        c.section('預覽、取消、搬移失敗')
        lib5 = sb.root / 'lib5'
        lib5.mkdir()
        (lib5 / 'bad.zip').write_bytes(b'junk' * 30)
        make_png_zip(lib5 / 'good.zip', seed=3)
        set_failed(sb.root / 'f5')
        out, res = capture(ac.check_library, lib5, True, None, True, None)
        c.check((lib5 / 'bad.zip').exists() and res['moved'] == [] and '預覽' in out, '預覽模式不搬任何東西')
        out, res = capture(ac.check_library, lib5, True, lambda n: False, False, None)
        c.check((lib5 / 'bad.zip').exists() and res['moved'] == [] and '已取消' in out, '回答 n 就不搬')
        c.check(not (sb.root / 'f5').exists(), '預覽與取消都不會去建失敗區資料夾')
        blocker = sb.root / 'f_is_a_file'
        blocker.write_text('x')
        set_failed(blocker / 'sub')
        out, res = capture(ac.check_library, lib5, True, None, False, None)
        c.check((lib5 / 'bad.zip').exists() and res['errors'] and '失敗區' in out,
                '失敗區建不起來：原檔留在原地、錯誤有回報，不會弄丟檔案')
        c.check(not list(Path(sb.root).glob('**/bad.zip.txt')), '搬失敗就不會產生 log')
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
        orig = ac.inspect_archive

        def boom(path, deep, seven_zip):
            if 'bad' in str(path):
                raise RuntimeError('unexpected')
            return orig(path, deep, seven_zip)
        ac.inspect_archive = boom
        try:
            rows = ac.run_check(files, True, workers=2, seven_zip=None, progress=lambda *_: None)
        finally:
            ac.inspect_archive = orig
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

        # ---------- 進度檔 checkpoint ----------
        c.section('進度檔：中斷後從上次繼續、已檢查且沒變動的不重讀')
        ac.clear_checkpoint()
        lib_c = sb.root / 'lib_ckpt'
        lib_c.mkdir()
        for i in range(6):
            make_png_zip(lib_c / f'good{i}.zip', seed=i)
        (lib_c / 'bad.zip').write_bytes(b'junk' * 30)
        set_failed(sb.root / 'f_ckpt')
        inspected = []
        real_inspect = ac.inspect_archive

        def spy_inspect(path, deep=True, seven_zip=ac._AUTO):
            inspected.append(Path(path).name)
            return real_inspect(path, deep, seven_zip)
        ac.inspect_archive = spy_inspect

        # 模擬 Ctrl+C：在主執行緒收到第 4 筆結果時丟 KeyboardInterrupt（與真實情況一樣是主執行緒收到）
        real_add = ac._Checkpointer.add
        count = {'n': 0}

        def interrupting_add(self, r):
            count['n'] += 1
            if count['n'] == 4:
                raise KeyboardInterrupt
            return real_add(self, r)
        ac._Checkpointer.add = interrupting_add
        asked_confirm = []
        try:
            out, res = capture(ac.check_library, lib_c, True, lambda n: asked_confirm.append(n) or True,
                               False, None, 1)
        finally:
            ac._Checkpointer.add = real_add
        c.check(res['interrupted'] is True and '進度已存' in out, '被 Ctrl+C 中斷：標記為中斷，並告訴使用者進度存在哪')
        c.check(asked_confirm == [] and (lib_c / 'bad.zip').exists(), '中斷後不會詢問搬移、也不搬任何東西')
        saved = ac.load_checkpoint()
        c.check(saved is not None and len(saved['entries']) == 3 and saved['complete'] is False,
                f"進度檔存在，記了中斷前已確定的 3 筆: {len(saved['entries']) if saved else None}")
        c.check(not Path(str(config.ARCHIVE_CHECK_CHECKPOINT_FILE) + '.tmp').exists(), '原子寫入：沒有留下 .tmp')

        c.section('接續：只檢查沒做過的，結果合併，做完清掉進度檔')
        inspected.clear()
        seen_info = []
        out, res = capture(ac.check_library, lib_c, True, None, False, None, 1,
                           resume=lambda info: seen_info.append(info) or True)
        c.check(len(seen_info) == 1 and seen_info[0]['reused'] == 3 and seen_info[0]['todo'] == 4,
                f'詢問時帶出「可沿用 3 個、還要檢查 4 個」: {seen_info[0] if seen_info else None}')
        c.check(len(inspected) == 4 and len(set(inspected)) == 4, f'只讀了沒做過的 4 個，沒有重讀: {len(inspected)}')
        c.check(res['total'] == 7 and res['counts']['ok'] == 6 and res['counts']['bad'] == 1,
                f"合併後 7 個的結果完整: {res['counts']}")
        c.check((sb.root / 'f_ckpt' / 'bad.zip').exists() and (sb.root / 'f_ckpt' / 'bad.zip.txt').exists()
                and not (lib_c / 'bad.zip').exists(), '壞的照常搬走並留 log')
        c.check(not config.ARCHIVE_CHECK_CHECKPOINT_FILE.exists(), '整輪做完、壞的也搬走了：進度檔自動刪除')
        c.check('從上次的進度繼續' in out, '輸出有說明是接續')

        c.section('不接續 / 檔案變動 / 不同來源或模式')
        (sb.root / 'f_ckpt' / 'bad.zip').rename(lib_c / 'bad.zip')       # 把壞的放回去重測
        (sb.root / 'f_ckpt' / 'bad.zip.txt').unlink()
        ac.clear_checkpoint()
        count['n'] = 0
        ac._Checkpointer.add = interrupting_add
        try:
            capture(ac.check_library, lib_c, True, None, False, None, 1)
        finally:
            ac._Checkpointer.add = real_add
        inspected.clear()
        out, res = capture(ac.check_library, lib_c, True, None, True, None, 1, resume=lambda info: False)
        c.check(len(inspected) == 7 and '丟掉上次的進度' in out, '回答不接續：丟掉進度、7 個全部重新檢查')

        ac.clear_checkpoint()
        count['n'] = 0
        ac._Checkpointer.add = interrupting_add
        try:
            capture(ac.check_library, lib_c, True, None, False, None, 1)
        finally:
            ac._Checkpointer.add = real_add
        kept = ac.load_checkpoint()['entries']
        victim = next(lib_c / k for k in kept if k.startswith('good'))
        victim.write_bytes(victim.read_bytes() + b'changed')          # 改了大小與內容
        inspected.clear()
        capture(ac.check_library, lib_c, True, None, True, None, 1, resume=lambda info: True)
        c.check(victim.name in inspected, '上次記過、但之後檔案變動了的包，會被重新檢查（不信任舊結果）')
        c.check(len(inspected) == 5, f'沒變動的 2 個沿用、其餘 5 個檢查: {len(inspected)}')

        ac.clear_checkpoint()
        count['n'] = 0
        ac._Checkpointer.add = interrupting_add
        try:
            capture(ac.check_library, lib_c, True, None, False, None, 1)
        finally:
            ac._Checkpointer.add = real_add
        asked = []
        inspected.clear()
        out, res = capture(ac.check_library, lib_c, False, None, True, None, 1, resume=lambda i: asked.append(i) or True)
        c.check(asked == [] and len(inspected) == 7 and '不同的來源資料夾或檢查模式' in out,
                '完整模式的進度不能拿來接續快速模式：不詢問、全部重新檢查')
        other = sb.root / 'lib_other'
        other.mkdir()
        make_png_zip(other / 'o.zip', seed=1)
        asked.clear()
        capture(ac.check_library, other, True, None, True, None, 1, resume=lambda i: asked.append(i) or True)
        c.check(asked == [], '別的來源資料夾的進度不會被拿來接續')

        c.section('預覽結果可以沿用；乾淨的檢查不留進度檔')
        ac.clear_checkpoint()
        inspected.clear()
        capture(ac.check_library, lib_c, True, None, True, None, 1)
        c.check(len(inspected) == 7 and ac.load_checkpoint() is not None and ac.load_checkpoint()['complete'] is True,
                '預覽跑完整輪：進度檔留著、標記為完成')
        inspected.clear()
        out, res = capture(ac.check_library, lib_c, True, None, False, None, 1, resume=lambda i: True)
        c.check('有問題的壓縮包（1 個' in out and 'bad.zip  →' in out,
                '沿用進度檔的結果時，壞檔的檔名與原因也會列在總結裡（不是只有數字）')
        c.check(inspected == [] and res['counts']['bad'] == 1 and len(res['moved']) == 1,
                '接著正式搬：不必重讀任何一個，直接沿用預覽的結果就搬了')
        c.check(not config.ARCHIVE_CHECK_CHECKPOINT_FILE.exists(), '搬完清掉進度檔')
        clean = sb.root / 'lib_clean'
        clean.mkdir()
        make_png_zip(clean / 'a.zip', seed=1)
        capture(ac.check_library, clean, True, None, False, None, 1)
        c.check(not config.ARCHIVE_CHECK_CHECKPOINT_FILE.exists(), '全部都好的檢查跑完：不留進度檔')

        c.section('總結的壞檔清單：含子資料夾路徑、有上限')
        ac.clear_checkpoint()
        lib_many = sb.root / 'lib_many'
        (lib_many / 'sub').mkdir(parents=True)
        for i in range(ac.BAD_LIST_MAX + 7):
            (lib_many / ('sub' if i % 2 else '.') / f'junk{i:03d}.zip').write_bytes(b'junk' * 30)
        out, res = capture(ac.check_library, lib_many, True, None, True, None, 1)
        c.check(f'有問題的壓縮包（{ac.BAD_LIST_MAX + 7} 個' in out and '另有 7 個' in out, f'列出前 {ac.BAD_LIST_MAX} 個，其餘寫「另有 7 個」')
        c.check('sub/junk001.zip  →' in out and 'junk000.zip  →' in out, '子資料夾裡的檔案顯示相對路徑（含資料夾）')
        ac.clear_checkpoint()

        c.section('內容指紋：大小與修改時間都一樣、內容卻不同，也要抓得到')
        ac.clear_checkpoint()
        small = sb.root / 'fp_small'
        small.write_bytes(b'hello archive')
        c.check(ac._fingerprint(small, small.stat().st_size) == ac._fingerprint(small, small.stat().st_size),
                '同一個檔案的指紋穩定')
        big = sb.root / 'fp_big'
        payload = bytearray(os.urandom(400 * 1024))
        big.write_bytes(bytes(payload))
        base_fp = ac._fingerprint(big, len(payload))
        for where, label in ((5, '檔頭'), (len(payload) - 5, '檔尾')):
            changed = bytearray(payload)
            changed[where] ^= 0xFF
            big.write_bytes(bytes(changed))
            c.check(ac._fingerprint(big, len(changed)) != base_fp, f'{label}改一個位元組，指紋就不同（大小不變）')
        mid = bytearray(payload)
        mid[200 * 1024] ^= 0xFF
        big.write_bytes(bytes(mid))
        c.check(ac._fingerprint(big, len(mid)) == base_fp,
                '【已知限制】大檔「正中間」被改、頭尾不變，指紋看不出來（完整檢查本來就是讀全檔，這裡只是接續時的快速比對）')

        lib_fp = sb.root / 'lib_fp'
        lib_fp.mkdir()
        file_a = stored_zip(lib_fp / 'a.zip', b'A' * 500)
        stored_zip(lib_fp / 'b.zip', b'B' * 500)
        (lib_fp / 'bad.zip').write_bytes(b'junk' * 30)            # 有壞檔，預覽後進度檔才會留著
        set_failed(sb.root / 'f_fp')

        def make_checkpoint_then_swap_a():
            """做出完成的進度檔，再把 a.zip 換成「大小一樣、修改時間也還原成一樣」但內容不同的檔案。"""
            ac.clear_checkpoint()
            ac.inspect_archive = real_inspect
            capture(ac.check_library, lib_fp, True, None, True, None, 1)
            st = os.stat(file_a)
            other = stored_zip(sb.root / 'a_other.zip', b'C' * 500)
            file_a.write_bytes(other.read_bytes())
            os.utime(file_a, ns=(st.st_atime_ns, st.st_mtime_ns))
            now = os.stat(file_a)
            assert now.st_size == st.st_size and now.st_mtime_ns == st.st_mtime_ns

        make_checkpoint_then_swap_a()
        inspected.clear()
        ac.inspect_archive = spy_inspect
        capture(ac.check_library, lib_fp, True, None, True, None, 1, resume=lambda i: True)
        c.check(inspected == ['a.zip'],
                f'a.zip 大小與時間都一樣但內容換了：只重檢它，b.zip 與 bad.zip 照常沿用（實際重檢 {inspected}）')

        stored_zip(file_a, b'A' * 500)
        ac.ARCHIVE_CHECK_FINGERPRINT = False
        try:
            make_checkpoint_then_swap_a()
            inspected.clear()
            capture(ac.check_library, lib_fp, True, None, True, None, 1, resume=lambda i: True)
            off_inspected = list(inspected)
            sig_off = ac._file_sig(file_a)
        finally:
            ac.ARCHIVE_CHECK_FINGERPRINT = True
        c.check(off_inspected == [] and sig_off[2] is None,
                '【關掉指紋就退回只看大小與時間】內容被換掉也不會發現（所以預設是開的）')
        inspected.clear()
        ac.inspect_archive = spy_inspect
        capture(ac.check_library, lib_fp, True, None, True, None, 1, resume=lambda i: True)
        c.check(sorted(inspected) == ['a.zip', 'b.zip', 'bad.zip'],
                '指紋關掉時存的進度檔，開啟指紋後不能沿用（沒有指紋就當成沒驗證過）')

        rows = ac.run_check([lib_fp / 'b.zip'], True, workers=1, seven_zip=None, progress=lambda *_: None)
        c.check(rows[0]['sig'] is not None and rows[0]['sig'][2] is not None, '簽章是在檢查前、工作執行緒裡量好的，附在結果上')
        ac.inspect_archive = real_inspect
        ac.clear_checkpoint()

        c.section('不確定的結果不記；進度檔壞掉不影響檢查')
        ac.clear_checkpoint()
        flaky = sb.root / 'lib_flaky'
        flaky.mkdir()
        make_png_zip(flaky / 'fine.zip', seed=1)
        make_png_zip(flaky / 'unreadable.zip', seed=2)

        def flaky_inspect(path, deep=True, seven_zip=ac._AUTO):
            if 'unreadable' in str(path):
                return ac._result('unreadable', reason='I/O')
            return real_inspect(path, deep, seven_zip)
        ac.inspect_archive = flaky_inspect
        try:
            capture(ac.check_library, flaky, True, None, False, None, 1)
        finally:
            ac.inspect_archive = spy_inspect
        kept = ac.load_checkpoint()
        c.check(kept is not None and list(kept['entries']) == ['fine.zip'],
                f"讀取錯誤的包不寫進進度檔（下次要重試）: {list(kept['entries']) if kept else None}")
        for label, junk in (('亂碼', b'\x00\x01 not a pickle at all {{{'), ('空檔', b''),
                            ('截斷的 pickle', pickle.dumps({'version': ac.CHECKPOINT_VERSION, 'entries': {}})[:-3]),
                            ('版本不對', pickle.dumps({'version': 99, 'entries': {}})),
                            ('舊版（沒有內容指紋）', pickle.dumps({'version': 2, 'entries': {}})),
                            ('舊版 JSON 進度檔', b'{"version": 1, "entries": {}}'),
                            ('不是 dict', pickle.dumps([1, 2, 3])),
                            ('entries 不是 dict', pickle.dumps({'version': ac.CHECKPOINT_VERSION, 'entries': [1]}))):
            config.ARCHIVE_CHECK_CHECKPOINT_FILE.write_bytes(junk)
            c.check(ac.load_checkpoint() is None, f'壞掉／版本不對的進度檔被忽略：{label}')
        ac.inspect_archive = flaky_inspect                    # unreadable.zip 一直是讀取錯誤，所以進度檔會一直留著
        out, res = capture(ac.check_library, flaky, True, None, True, None, 1)
        c.check(res is not None and res['total'] == 2, '進度檔壞掉時照常整個重新檢查')
        c.check(ac.load_checkpoint() is not None, '重新檢查之後進度檔又被正常寫好了')
        entries = ac.load_checkpoint()['entries']
        c.check(isinstance(entries['fine.zip'], tuple) and len(entries['fine.zip']) == 3
                and all(isinstance(x, int) for x in entries['fine.zip']),
                '「完整」的記錄只有 (大小, 修改時間, 內容指紋) 三個整數，檔案才小')
        (flaky / 'broken.zip').write_bytes(b'junk' * 30)
        ac.clear_checkpoint()
        capture(ac.check_library, flaky, True, None, True, None, 1)
        be = ac.load_checkpoint()['entries']['broken.zip']
        c.check(len(be) == 7 and be[3] == 'unopenable' and 'BadZipFile' in be[5],
                f'「有問題」的記錄帶 kind、逐成員明細、原因: {be[3:4]}')
        r_back = ac._result_from_entry(be, flaky / 'broken.zip')
        c.check(r_back['status'] == 'bad' and r_back['kind'] == be[3] and r_back['reason'] == be[6],
                '記錄還原回來的結果與原本一致')
        stale = ac.load_checkpoint()
        stale['entries']['fine.zip'] = {'sig': [1, 2], 'status': 'ok'}      # 舊格式（dict）
        ac.save_checkpoint(stale)
        asked_stale = []
        capture(ac.check_library, flaky, True, None, True, None, 1,
                resume=lambda i: asked_stale.append(i) or True)
        c.check(asked_stale and asked_stale[0]['reused'] == 1 and asked_stale[0]['todo'] == 2,
                f'格式不認得的單筆記錄不沿用（只重檢那一個，加上讀取錯誤的那個），其餘照常沿用: {asked_stale[:1]}')
        (flaky / 'broken.zip').unlink()
        ac.clear_checkpoint()
        c.check(ac.save_checkpoint({'x': 1}, sb.root) is False, '寫不進去（路徑是資料夾）只回傳 False，不丟例外')
        ac.inspect_archive = real_inspect

        c.section('存檔頻率：每完成 CHECKPOINT_EVERY 個存一次，不是每個都存')
        ac.inspect_archive = real_inspect
        writes = []
        real_save = ac.save_checkpoint
        ac.save_checkpoint = lambda data, path=None: writes.append(len(data['entries'])) or real_save(data, path)
        old_every = ac.CHECKPOINT_EVERY
        try:
            ac.CHECKPOINT_EVERY = 9999
            capture(ac.check_library, lib_c, True, None, True, None, 1)
            lazy = len(writes)
            writes.clear()
            ac.CHECKPOINT_EVERY = 3
            capture(ac.check_library, lib_c, True, None, True, None, 1, resume=lambda i: False)
            every3 = list(writes)
            writes.clear()
            ac.CHECKPOINT_EVERY = 1
            capture(ac.check_library, lib_c, True, None, True, None, 1, resume=lambda i: False)
            every1 = len(writes)
        finally:
            ac.CHECKPOINT_EVERY = old_every
            ac.save_checkpoint = real_save
        c.check(lazy == 2, f'間隔很大時只在「結束前」與「整輪完成」各存一次（實際 {lazy} 次）')
        c.check(every3[:2] == [3, 6], f'每 3 個存一次：第一次存時有 3 筆、第二次 6 筆（實際 {every3}）')
        n_lib = len(ac.find_archives(lib_c))
        c.check(every1 == n_lib + 2, f'每 1 個存一次：{n_lib} 個結果各存一次，再加結束前與完成各一次（實際 {every1}）')
        c.check(old_every == 100, 'CHECKPOINT_EVERY 預設是 100')
        ac.clear_checkpoint()

        c.section('詢問文字')
        feed_input(ac, [''])
        out, yes = capture(ac.ask_resume, {'reused': 12, 'bad': 2, 'todo': 30, 'updated': 1700000000}, ac.input)
        c.check(yes is True and '12' in out and '30' in out and '2 個有問題' in out, 'Enter = 繼續，並列出可沿用／要檢查的數量')
        feed_input(ac, ['n'])
        out, yes = capture(ac.ask_resume, {'reused': 1, 'bad': 0, 'todo': 1, 'updated': None}, ac.input)
        c.check(yes is False, '回答 n = 不接續')

        # ---------- 5. 命令列 ----------
        ac.clear_checkpoint()
        ac.inspect_archive = real_inspect
        c.section('命令列 archive_check.py')
        lib6 = sb.root / 'lib6'
        lib6.mkdir()
        (lib6 / 'bad.zip').write_bytes(b'junk' * 30)
        make_png_zip(lib6 / 'good.zip', seed=3)
        set_failed(sb.root / 'f6')
        out, rc = capture(ac.main, ['--src', str(lib6), '--dry-run'])
        c.check(rc == 0 and (lib6 / 'bad.zip').exists(), '--dry-run 不搬')
        feed_input(ac, ['', 'n'])               # 上一步預覽留下了進度：先 Enter 接續，再回答不搬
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

        lib8 = sb.root / 'lib8'
        lib8.mkdir()
        (lib8 / 'bad.zip').write_bytes(b'junk' * 30)
        make_png_zip(lib8 / 'good.zip', seed=3)
        set_failed(sb.root / 'f8')
        ac.clear_checkpoint()
        capture(ac.main, ['--src', str(lib8), '--dry-run'])
        c.check(ac.load_checkpoint() is not None, '預覽後留下進度檔')
        feed_input(ac, [])                                      # 任何詢問都會因為沒有答案而爆掉
        spied = []
        ac.inspect_archive = lambda path, deep=True, seven_zip=ac._AUTO: spied.append(1) or real_inspect(path, deep, seven_zip)
        try:
            out, rc = capture(ac.main, ['--src', str(lib8), '--resume', '--yes'])
        finally:
            ac.inspect_archive = real_inspect
        c.check(rc == 0 and spied == [] and (sb.root / 'f8' / 'bad.zip').exists(),
                '--resume：不詢問、直接接續（一個都沒重讀）並搬走壞的')
        (lib8 / 'bad.zip').write_bytes(b'junk' * 30)
        capture(ac.main, ['--src', str(lib8), '--dry-run'])
        spied.clear()
        ac.inspect_archive = lambda path, deep=True, seven_zip=ac._AUTO: spied.append(1) or real_inspect(path, deep, seven_zip)
        try:
            out, rc = capture(ac.main, ['--src', str(lib8), '--fresh', '--dry-run'])
        finally:
            ac.inspect_archive = real_inspect
        c.check(rc == 0 and len(spied) == 2, '--fresh：忽略進度檔、全部重新檢查')
        ac.clear_checkpoint()

        # ---------- 6. 選單 ----------
        c.section('搬移工具選單 [V]')
        out, _ = capture(mv.print_menu, [])
        c.check('[V] 檢查所有壓縮包完整性' in out and '失敗區' in out, '選單上有 [V]，並說明壞的搬到失敗區')
        lib7 = sb.root / 'lib7'
        lib7.mkdir()
        (lib7 / 'bad.zip').write_bytes(b'junk' * 30)
        make_png_zip(lib7 / 'good.zip', seed=3)
        set_failed(sb.root / 'f7')

        ac.clear_checkpoint()
        feed_input(mv, ['Q'])
        out, _ = capture(mv.run_archive_check_menu, lib7)
        c.check('上次的檢查進度' not in out, '沒有進度檔時，選單不提')
        ac.save_checkpoint({'version': ac.CHECKPOINT_VERSION, 'src': str(lib7), 'deep': True, 'started': 1,
                            'updated': 1, 'complete': False, 'total': 3, 'entries': {'a.zip': {}, 'b.zip': {}}})
        feed_input(mv, ['Q'])
        out, _ = capture(mv.run_archive_check_menu, lib7)
        c.check('上次的檢查進度' in out and '2 個結果' in out, '有進度檔時，選單先提示並說明已記錄幾個結果')
        ac.clear_checkpoint()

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
        feed_input(mv, ['', '', 'n'])           # 模式 Enter → 發現預覽留下的進度 Enter 接續 → 不搬
        out, res = capture(mv.run_archive_check_menu, lib7)
        c.check(res['counts']['bad'] == 1 and (lib7 / 'bad.zip').exists() and '已取消' in out,
                'Enter 完整檢查 → 詢問時回答 n：不搬')
        feed_input(mv, ['K', ''])               # 快速模式與上次的完整模式不同：不能接續、不會問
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
            sb.sync(ac, cu, mv, resize)
            feed_input(mv, ['v', 'Q'])               # 小寫也要認得
            out, _ = capture(mv.main)
        finally:
            mv.run_archive_check_menu = real_menu
        c.check(len(calls) == 1 and Path(calls[0]) == lib7.resolve(), '主選單輸入 V（大小寫皆可）會進入檢查功能，帶入來源資料夾')

    return c.finish()


if __name__ == '__main__':
    sys.exit(main())
