"""壓縮包完整性檢查：掃整個來源收藏庫，壞掉的包照 resize.py 的做法搬到失敗區（FAILED_DIR）並留 log

用法：
    搬移工具選單的 [V]，或直接執行：
    python archive_check.py [--quick] [--yes] [--dry-run] [--workers N]

判定與處置都和 resize.py 解壓失敗時一樣：
    * 判定：7-Zip 與 Python（zip 逐成員）都讀不好才算失敗；缺 7-Zip 無法處理的格式不當成壞檔
    * 狀態：整包打不開 = unopenable；整包可開但有內容物壞掉 = partial（附逐成員明細）
    * 處置：搬到 FAILED_DIR（直接呼叫 resize.move_to_failed_dir）→ 搬完才用
            resize.write_failed_report 產生同名 .txt log。搬之前會確認壓縮包與 log 的名字
            在失敗區都沒被占用，同名就加 (1)(2) 序號，永不覆蓋
    * 唯一差別：這裡只「讀」不「寫」——逐成員讀到底驗 CRC，不會把內容解壓到磁碟

檢查結果分五種，只有 bad 會被搬走：
    ok          完整
    bad         確定壞了（partial / unopenable，見上）
    unreadable  讀檔時發生 I/O 錯誤（磁碟離線、權限、被占用）——可能只是暫時的，不搬
    unsure      Python 無法判斷（例如不支援的壓縮方式）又沒有 7-Zip 可複查——不搬
    skipped     rar / 7z 但找不到 7-Zip（與 resize 的 no_tool 一樣：保留原地）

兩種模式：
    完整（預設）  讀完每個成員校驗 CRC，能抓到「檔頭正常、內容壞掉」；大收藏庫會花很久
    快速（--quick）只檢查壓縮包結構，能抓到截斷與損毀的檔頭，抓不到內容壞掉
"""
import argparse
import re
import subprocess
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from config import SOURCE_DIR, FAILED_DIR, ARCHIVE_EXTENSIONS, ARCHIVE_CHECK_WORKERS
import common_utils
from common_utils import clean_str

PROGRESS_EVERY = 100         # 每檢查幾個印一次進度
SEVEN_ZIP_TIMEOUT = 3600     # 單一壓縮包的 7-Zip 檢查上限（秒）
TEMP_SUFFIX = '_temp_processing.zip'   # resize 重新打包時的暫存檔，不是收藏
WHOLE_ARCHIVE = '(整個壓縮檔)'          # 沒有逐成員明細時，log 裡代表整包的名稱
UNIDENTIFIED = '(無法逐一辨識)'

_AUTO = object()             # 「用 common_utils 找到的 7-Zip」的預設值（測試可傳 None 模擬沒裝）


def _short(msg, limit=200):
    msg = ' '.join(str(msg).split())
    return msg if len(msg) <= limit else msg[:limit - 1] + '…'


class _ReadError(Exception):
    """讀檔時發生 I/O 錯誤：可能只是暫時的，不能據此判定壓縮包壞了。"""


class _Unusable(Exception):
    """7-Zip 本身沒辦法給出判斷（逾時、叫不起來）。"""


# ================= 檢查本體（回傳 (state, members, err_msg)）=================
# state：ok / unopenable / partial / unsure / unreadable
def _scan_zip(path, deep):
    """Python 逐成員讀到底（驗 CRC，不寫磁碟）。失敗明細的格式與 resize 的逐成員解壓相同。"""
    try:
        zf = zipfile.ZipFile(path, 'r')
    except OSError as e:
        return 'unreadable', [], f"讀檔 I/O 錯誤: {_short(e)}"
    except Exception as e:
        return 'unopenable', [], f"zipfile 無法開啟壓縮檔: {type(e).__name__}: {_short(e)}"

    failed, unsupported = [], 0
    try:
        with zf:
            infos = zf.infolist()
            if deep:
                for item in infos:
                    if item.is_dir():
                        continue
                    try:
                        with zf.open(item) as fh:
                            while fh.read(1 << 20):
                                pass
                    except OSError as e:
                        raise _ReadError(e)
                    except NotImplementedError as e:
                        unsupported += 1
                        failed.append((item.filename, f"NotImplementedError: {_short(e)}"))
                    except Exception as e:
                        failed.append((item.filename, f"{type(e).__name__}: {_short(e)}"))
    except _ReadError as e:
        return 'unreadable', [], f"讀檔 I/O 錯誤: {_short(e)}"
    except Exception as e:
        return 'unopenable', [], f"zipfile 讀取成員清單失敗: {type(e).__name__}: {_short(e)}"

    if not failed:
        return 'ok', [], ''
    if unsupported == len(failed):
        return 'unsure', failed, "Python 不支援這種壓縮方式，無法判斷"
    return 'partial', failed, ''


_ERROR_LINE = re.compile(r'^ERROR: (.+?) : (.+)$')


def _run_7z(exe, mode, path):
    """跑 7-Zip，回傳 CompletedProcess；逾時或叫不起來時丟 _Unusable。

    stdin 接 DEVNULL：遇到加密檔 7z 會等密碼輸入，不接上整支程式就卡住。
    檔名放在 `--` 之後：- 開頭的檔名才不會被當成參數。
    """
    try:
        return subprocess.run([exe, mode, '-y', '--', str(path)], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True,
                              errors='ignore', timeout=SEVEN_ZIP_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise _Unusable(f"7-Zip 檢查超過 {SEVEN_ZIP_TIMEOUT} 秒，無法判斷")
    except OSError as e:
        raise _Unusable(f"無法呼叫 7-Zip: {_short(e)}")


def _scan_7z(path, deep, exe):
    """用 7-Zip 檢查（deep → t 校驗內容；否則 l 只讀結構）。結束代碼 0 成功、1 非致命警告，2 以上致命。"""
    try:
        res = _run_7z(exe, 't' if deep else 'l', path)
    except _Unusable as e:
        return 'unsure', [], str(e)
    if res.returncode in (0, 1):
        return 'ok', [], ''

    text = res.stderr + '\n' + res.stdout
    tail = [ln for ln in text.splitlines() if ln.strip()]
    err = f"7-Zip 判定損毀 (代碼 {res.returncode}): {_short(tail[-1] if tail else '')}"
    if not deep:
        return 'unopenable', [], err
    members = []
    for ln in text.splitlines():
        m = _ERROR_LINE.match(ln.strip())
        if m:
            members.append((m.group(2), m.group(1)))
    if members:
        return 'partial', members, err
    # 沒有逐成員明細：能列出清單就是「部分壞掉」，列不出來就是「整包打不開」（與 resize 的判斷相同）
    try:
        listing = _run_7z(exe, 'l', path)
    except _Unusable:
        return 'partial', [(UNIDENTIFIED, err)], err
    if listing.returncode in (0, 1):
        return 'partial', [(UNIDENTIFIED, err)], err
    return 'unopenable', [], err


def inspect_archive(path, deep=True, seven_zip=_AUTO):
    """檢查單一壓縮包，回傳 dict：status / kind / members / reason / err。

    status：ok / bad / unreadable / unsure / skipped（只有 bad 會被搬走）
    kind  ：bad 時才有，'partial'（整包可開、部分內容壞）或 'unopenable'（整包打不開），與 resize 相同
    members：[(內容物名稱, 失敗原因)]，寫進 log 用
    err   ：log 的「原始錯誤詳情」
    """
    exe = common_utils.SEVEN_ZIP_PATH if seven_zip is _AUTO else seven_zip
    ext = Path(path).suffix.lower()

    if ext == '.zip':
        state, members, err = _scan_zip(path, deep)
        if state in ('unopenable', 'partial', 'unsure') and exe:
            # resize 解壓時是 7-Zip 優先：它能開就算好的，兩邊都失敗才算壞
            s7, m7, e7 = _scan_7z(path, deep, exe)
            if s7 == 'ok':
                state, members, err = 'ok', [], ''
            elif state == 'unsure':
                state, members, err = s7, m7, e7
            elif s7 != 'unsure':
                err = ' | '.join(x for x in (e7, err) if x)
    else:
        if not exe:
            return _result('skipped', reason=f"沒有 7-Zip，無法檢查 {ext}")
        state, members, err = _scan_7z(path, deep, exe)

    if state == 'ok':
        return _result('ok')
    if state in ('unopenable', 'partial'):
        return _result('bad', kind=state, members=members, err=err,
                       reason=_describe(state, members, err))
    return _result(state, reason=err)


def _describe(kind, members, err):
    if kind == 'unopenable' or not members:
        return _short(err) or '整個壓縮檔打不開或格式不受支援'
    first_name, first_why = members[0]
    more = f"等 {len(members)} 個內容物" if len(members) > 1 else ''
    return f"{clean_str(first_name)}{more} 讀取失敗: {_short(first_why, 120)}"


def _result(status, kind=None, members=None, err='', reason=''):
    return {'status': status, 'kind': kind, 'members': members or [], 'err': err, 'reason': reason}


def check_archive(path, deep=True, seven_zip=_AUTO):
    """檢查單一壓縮包，回傳 (status, reason)。需要逐成員明細請用 inspect_archive。"""
    r = inspect_archive(path, deep, seven_zip)
    return r['status'], r['reason']


# ================= 掃描與搬移 =================
def find_archives(src_path, failed_dir=None):
    """列出要檢查的壓縮包；失敗區（若在來源底下）與 resize 的暫存檔不算。"""
    src = Path(src_path)
    failed = None
    if failed_dir:
        try:
            failed = Path(failed_dir).resolve()
        except OSError:
            failed = None
    found = []
    for f in src.rglob('*'):
        if not f.is_file() or f.suffix.lower() not in ARCHIVE_EXTENSIONS:
            continue
        if f.name.endswith(TEMP_SUFFIX):
            continue
        if failed is not None:
            try:
                f.resolve().relative_to(failed)
                continue
            except ValueError:
                pass
        found.append(f)
    return found


def run_check(files, deep=True, workers=None, seven_zip=_AUTO, progress=print):
    """檢查一批壓縮包，回傳 [inspect_archive 的結果 + 'path', ...]（依輸入順序）。

    Ctrl+C 會停止後續檢查，回傳已完成的部分。
    """
    workers = max(1, workers or ARCHIVE_CHECK_WORKERS)
    results = {}
    total = len(files)
    done = 0
    pool = ThreadPoolExecutor(max_workers=workers)
    futures = {}
    try:
        futures = {pool.submit(inspect_archive, f, deep, seven_zip): f for f in files}
        for fut in as_completed(futures):
            f = futures[fut]
            try:
                r = fut.result()
            except Exception as e:           # 檢查本身出意外：不能當成壞檔，也不能拖垮整批
                r = _result('unsure', reason=f"檢查時發生例外: {type(e).__name__}: {_short(e)}")
            r['path'] = f
            results[f] = r
            done += 1
            if r['status'] == 'bad':
                progress(f"   ❌ {clean_str(str(f))}\n      └─ {clean_str(r['reason'])}")
            if done % PROGRESS_EVERY == 0 and done != total:
                progress(f"   … 已檢查 {done} / {total}")
    except KeyboardInterrupt:
        for fut in futures:
            fut.cancel()
        progress(f"\n⏹️ 已中斷，這輪只檢查了 {done} / {total} 個")
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    return [results[f] for f in files if f in results]


def move_bad_to_failed(bad):
    """把判定壞掉的包搬到失敗區並留 log，回傳 (搬成功的 [(原路徑, 新路徑)], 失敗的 [(原路徑, 原因)])。

    直接用 resize.py 解壓失敗時的同一組函式：
      1. move_to_failed_dir：先確認壓縮包與 log 的名字在失敗區都沒被占用（同名加 (1)(2) 序號），再搬
      2. write_failed_report：搬完之後才用「搬進去之後的實際檔名」產生同名 .txt log
    整包打不開（unopenable）時 resize 原本不寫 log；這裡一樣寫一份，把原因記在 log 裡，
    不然失敗區裡的檔案看不出為什麼被搬來。
    """
    import resize                         # 延後載入：選單啟動不必為了這個多載一次 Pillow
    moved, errors = [], []
    for r in bad:
        src = Path(r['path'])
        dst = resize.move_to_failed_dir(src)
        if not dst:
            errors.append((src, '搬移到失敗區失敗（原檔保留在原地）'))
            continue
        members = r['members'] or [(WHOLE_ARCHIVE, r['err'] or r['reason'])]
        resize.write_failed_report(dst, members, r['err'])
        moved.append((src, Path(dst)))
    return moved, errors


# ================= 主流程 =================
def summarize(results):
    counts = {k: 0 for k in ('ok', 'bad', 'unreadable', 'unsure', 'skipped')}
    for r in results:
        counts[r['status']] = counts.get(r['status'], 0) + 1
    return counts


def check_library(src_path, deep=True, confirm=None, dry_run=False, seven_zip=_AUTO,
                  workers=None, out=print):
    """檢查整個來源收藏庫，壞的搬到失敗區。回傳 dict 摘要（方便測試與呼叫端使用）。

    confirm：搬移前的確認函式 confirm(bad_count) -> bool；None 表示不問直接搬。
    dry_run：只檢查、列出，不搬任何東西。
    """
    src = Path(src_path)
    if not src.exists():
        out(f"❌ 錯誤：來源目錄 [{src_path}] 不存在喵！")
        return None

    files = find_archives(src, FAILED_DIR)
    exe = common_utils.SEVEN_ZIP_PATH if seven_zip is _AUTO else seven_zip
    mode = '完整（逐成員讀到底校驗 CRC）' if deep else '快速（只檢查壓縮包結構）'
    out(f"🔎 檢查 [{clean_str(str(src))}] 底下 {len(files)} 個壓縮包｜模式：{mode}")
    if not exe:
        non_zip = sum(1 for f in files if f.suffix.lower() != '.zip')
        if non_zip:
            out(f"⚠️ 找不到 7-Zip：{non_zip} 個 rar / 7z 會被跳過（保留原地）；zip 仍會用 Python 檢查")
    if not files:
        out("💡 沒有壓縮包可檢查喵！")
        return {'total': 0, 'counts': summarize([]), 'moved': [], 'errors': [], 'results': []}

    results = run_check(files, deep, workers, seven_zip, out)
    counts = summarize(results)
    bad = [r for r in results if r['status'] == 'bad']

    out("\n" + "-" * 65)
    out(f"📊 檢查了 {len(results)} 個：完整 {counts['ok']}｜有問題 {counts['bad']}"
        f"｜讀取錯誤 {counts['unreadable']}｜無法判斷 {counts['unsure']}｜跳過 {counts['skipped']}")
    for key, label in (('unreadable', '讀取發生 I/O 錯誤（可能是暫時的，沒有搬動，稍後可再檢查一次）'),
                       ('unsure', '無法判斷是否損毀（沒有搬動）')):
        rows = [r for r in results if r['status'] == key]
        if rows:
            out(f"⚠️ {len(rows)} 個{label}：")
            for r in rows[:20]:
                out(f"   · {clean_str(str(r['path']))}  ({clean_str(r['reason'])})")
            if len(rows) > 20:
                out(f"   … 另有 {len(rows) - 20} 個")
    if counts['skipped']:
        out(f"⏭️ {counts['skipped']} 個 rar / 7z 因為沒有 7-Zip 而沒有檢查（保留原地）")

    summary = {'total': len(results), 'counts': counts, 'moved': [], 'errors': [],
               'results': results}
    if not bad:
        out("✅ 沒有發現有問題的壓縮包喵！")
        return summary
    if dry_run:
        out(f"👀 預覽模式：發現 {len(bad)} 個有問題的壓縮包，沒有搬動任何檔案")
        return summary
    if confirm is not None and not confirm(len(bad)):
        out("💡 已取消，沒有搬動任何檔案喵！")
        return summary

    out(f"\n📦 開始把 {len(bad)} 個有問題的壓縮包搬到失敗區 [{clean_str(str(FAILED_DIR))}]：")
    moved, errors = move_bad_to_failed(bad)
    summary['moved'], summary['errors'] = moved, errors
    out(f"✅ 已搬 {len(moved)} 個到失敗區（每個旁邊有同名 .txt log 記錄原因）")
    for src_f, why in errors:
        out(f"   ⚠️ {clean_str(str(src_f))}: {clean_str(why)}")
    if moved:
        out("💡 排行榜快取不會自動更新；下次跑分析或選 [E] 追加解析後就會反映喵！")
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description='檢查來源收藏庫裡所有壓縮包的完整性，壞的搬到失敗區並留 log')
    parser.add_argument('--quick', action='store_true', help='快速模式：只檢查壓縮包結構，不校驗內容')
    parser.add_argument('--yes', action='store_true', help='發現問題時不再詢問，直接搬')
    parser.add_argument('--dry-run', action='store_true', help='只檢查與列出，不搬任何檔案')
    parser.add_argument('--src', default=None, help=f'要檢查的資料夾（預設 {SOURCE_DIR}）')
    parser.add_argument('--workers', type=int, default=None,
                        help=f'同時檢查幾個包（預設取 config.ARCHIVE_CHECK_WORKERS = {ARCHIVE_CHECK_WORKERS}）。'
                             '機械硬碟或網路碟建議 1~2，SSD 可以調高')
    args = parser.parse_args(argv)

    def confirm(n):
        if args.yes:
            return True
        return input(f"❓ 要把這 {n} 個有問題的壓縮包搬到失敗區 [{FAILED_DIR}] 嗎？(Y/n): ").strip().lower() != 'n'

    result = check_library(args.src or SOURCE_DIR, deep=not args.quick, confirm=confirm,
                           dry_run=args.dry_run, workers=args.workers)
    return 1 if result is None else 0


if __name__ == '__main__':
    sys.exit(main())
