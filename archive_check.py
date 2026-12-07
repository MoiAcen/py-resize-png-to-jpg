"""壓縮包完整性檢查：掃整個來源收藏庫，把壞掉的包搬到失敗區（FAILED_DIR）待查

用法：
    搬移工具選單的 [V]，或直接執行：
    python archive_check.py [--quick] [--yes] [--dry-run]

判斷標準與 resize.py 一致：resize 解壓時「7-Zip 與 Python 都打不開」才算失敗並搬去失敗區，
所以這裡 zip 先用 Python 的 zipfile 檢查，判為異常時若有 7-Zip 會再用它複查一次——
只有兩邊都判壞才算壞，避免把「Python 不支援但 7-Zip 能開」的包誤判成壞檔。

檢查結果分五種，只有 bad 會被搬走：
    ok          完整
    bad         確定壞了：結構損毀、被截斷、CRC 不符、需要密碼
    unreadable  讀檔時發生 I/O 錯誤（磁碟離線、權限、被占用）——可能只是暫時的，不搬
    unsure      Python 無法判斷（例如不支援的壓縮方式）又沒有 7-Zip 可複查——不搬
    skipped     rar / 7z 但找不到 7-Zip，沒辦法檢查——不搬

兩種模式：
    完整（預設）  讀完每個檔案校驗 CRC，能抓到「檔頭正常、內容壞掉」；大收藏庫會花很久
    快速（--quick）只檢查壓縮包結構，能抓到截斷與損毀的檔頭，抓不到內容壞掉
"""
import argparse
import os
import shutil
import subprocess
import sys
import time
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from config import SOURCE_DIR, FAILED_DIR, ARCHIVE_EXTENSIONS, ARCHIVE_CHECK_WORKERS
import common_utils
from common_utils import clean_str, get_safe_destination, TEXT_IO

PROGRESS_EVERY = 100         # 每檢查幾個印一次進度
SEVEN_ZIP_TIMEOUT = 3600     # 單一壓縮包的 7-Zip 檢查上限（秒）
TEMP_SUFFIX = '_temp_processing.zip'   # resize 重新打包時的暫存檔，不是收藏

_AUTO = object()             # 「用 common_utils 找到的 7-Zip」的預設值（測試可傳 None 模擬沒裝）


def _short(msg, limit=200):
    msg = ' '.join(str(msg).split())
    return msg if len(msg) <= limit else msg[:limit - 1] + '…'


# ================= 單一壓縮包的檢查 =================
def _check_zip_python(path, deep):
    """用 zipfile 檢查，回傳 (status, reason)。"""
    try:
        with zipfile.ZipFile(path, 'r') as zf:
            zf.infolist()
            if deep:
                first_bad = zf.testzip()
                if first_bad:
                    return 'bad', f"內容校驗失敗（CRC 不符）: {first_bad}"
        return 'ok', ''
    except zipfile.BadZipFile as e:
        return 'bad', f"zip 結構損毀或被截斷: {_short(e)}"
    except NotImplementedError as e:
        return 'unsure', f"Python 不支援這種壓縮方式: {_short(e)}"
    except RuntimeError as e:
        text = str(e).lower()
        if 'encrypted' in text or 'password' in text:
            return 'bad', "需要密碼（加密的壓縮包，resize 也解不開）"
        return 'bad', f"讀取時出錯: {_short(e)}"
    except (EOFError, zlib.error, ValueError, OverflowError) as e:
        return 'bad', f"壓縮資料毀損: {type(e).__name__}: {_short(e)}"
    except OSError as e:
        return 'unreadable', f"讀檔 I/O 錯誤: {_short(e)}"


def _check_with_7z(path, deep, exe):
    """用 7-Zip 檢查（deep → t 校驗，否則 l 只讀結構），回傳 (status, reason)。

    7-Zip 結束代碼：0 成功、1 警告（非致命，包仍可用）、2 以上致命錯誤。
    stdin 接 DEVNULL：遇到加密檔 7z 會等密碼輸入，不接上整支程式就卡住。
    """
    cmd = [exe, 't' if deep else 'l', '-y', '--', str(path)]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             stdin=subprocess.DEVNULL, text=True, errors='ignore',
                             timeout=SEVEN_ZIP_TIMEOUT)
    except subprocess.TimeoutExpired:
        return 'unsure', f"7-Zip 檢查超過 {SEVEN_ZIP_TIMEOUT} 秒，無法判斷"
    except OSError as e:
        return 'unsure', f"無法呼叫 7-Zip: {_short(e)}"
    if res.returncode in (0, 1):
        return 'ok', ''
    detail = (res.stderr.strip() or res.stdout.strip()).splitlines()
    tail = detail[-1] if detail else ''
    low = (res.stderr + res.stdout).lower()
    if 'password' in low:
        return 'bad', "需要密碼（加密的壓縮包，resize 也解不開）"
    return 'bad', f"7-Zip 判定損毀 (代碼 {res.returncode}): {_short(tail)}"


def check_archive(path, deep=True, seven_zip=_AUTO):
    """檢查單一壓縮包，回傳 (status, reason)。status 見模組說明。"""
    exe = common_utils.SEVEN_ZIP_PATH if seven_zip is _AUTO else seven_zip
    ext = Path(path).suffix.lower()

    if ext == '.zip':
        status, reason = _check_zip_python(path, deep)
        if status in ('bad', 'unsure') and exe:
            # resize 解壓時也是 7-Zip 優先：兩邊都判壞才算壞
            status2, reason2 = _check_with_7z(path, deep, exe)
            if status2 == 'ok':
                return 'ok', ''
            if status == 'bad' and status2 == 'bad':
                return 'bad', f"{reason}；7-Zip 複查也失敗: {reason2}"
            if status == 'bad':           # 7-Zip 本身出狀況（逾時等）：以 Python 的判斷為準
                return 'bad', reason
            return status2, reason2
        return status, reason

    if not exe:
        return 'skipped', f"沒有 7-Zip，無法檢查 {ext}"
    return _check_with_7z(path, deep, exe)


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
    """檢查一批壓縮包，回傳 [{'path', 'status', 'reason'}, ...]（依輸入順序）。

    Ctrl+C 會停止後續檢查，回傳已完成的部分並在第一筆之前標上 interrupted。
    """
    workers = max(1, workers or ARCHIVE_CHECK_WORKERS)
    results = {}
    total = len(files)
    done = 0
    interrupted = False
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        futures = {pool.submit(check_archive, f, deep, seven_zip): f for f in files}
        for fut in as_completed(futures):
            f = futures[fut]
            try:
                status, reason = fut.result()
            except Exception as e:           # 檢查本身出意外：不能當成壞檔，也不能拖垮整批
                status, reason = 'unsure', f"檢查時發生例外: {type(e).__name__}: {_short(e)}"
            results[f] = {'path': f, 'status': status, 'reason': reason}
            done += 1
            if status == 'bad':
                progress(f"   ❌ {clean_str(str(f))}\n      └─ {clean_str(reason)}")
            if done % PROGRESS_EVERY == 0 and done != total:
                progress(f"   … 已檢查 {done} / {total}")
    except KeyboardInterrupt:
        interrupted = True
        for fut in futures:
            fut.cancel()
        progress(f"\n⏹️ 已中斷，這輪只檢查了 {done} / {total} 個")
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    ordered = [results[f] for f in files if f in results]
    if ordered and interrupted:
        ordered[0]['interrupted'] = True
    return ordered


def write_reason_file(dst_path, reason, source_path):
    """在失敗區寫一份與壓縮包同名的 .txt，說明為什麼被搬來。"""
    report = Path(str(dst_path) + '.txt')
    try:
        report.write_text("\n".join([
            "壓縮包完整性檢查：判定有問題",
            "=" * 60,
            f"壓縮檔  : {clean_str(dst_path.name)}",
            f"原路徑  : {clean_str(str(source_path))}",
            f"檢查時間: {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"原因    : {clean_str(reason)}",
            "",
        ]), **TEXT_IO)
        return True
    except Exception:
        return False


def move_bad_to_failed(bad, failed_dir=None):
    """把判定壞掉的包搬到失敗區（同名自動加序號、永不覆蓋），回傳 (搬成功清單, 失敗清單)。"""
    base = Path(failed_dir if failed_dir is not None else FAILED_DIR)
    moved, errors = [], []
    try:
        base.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        return [], [(r['path'], f"無法建立失敗區 [{base}]: {e}") for r in bad]
    for r in bad:
        src = Path(r['path'])
        try:
            dst = get_safe_destination(base / src.name)
            shutil.move(str(src), str(dst))
            write_reason_file(dst, r['reason'], src)
            moved.append((src, dst))
        except Exception as e:
            errors.append((src, f"{type(e).__name__}: {e}"))
    return moved, errors


# ================= 主流程 =================
def summarize(results):
    counts = {k: 0 for k in ('ok', 'bad', 'unreadable', 'unsure', 'skipped')}
    for r in results:
        counts[r['status']] = counts.get(r['status'], 0) + 1
    return counts


def check_library(src_path, deep=True, confirm=None, dry_run=False, seven_zip=_AUTO,
                  failed_dir=None, workers=None, out=print):
    """檢查整個來源收藏庫，壞的搬到失敗區。回傳 dict 摘要（方便測試與呼叫端使用）。

    confirm：搬移前的確認函式 confirm(bad_count) -> bool；None 表示不問直接搬。
    dry_run：只檢查、列出，不搬任何東西。
    """
    failed_dir = failed_dir if failed_dir is not None else FAILED_DIR
    src = Path(src_path)
    if not src.exists():
        out(f"❌ 錯誤：來源目錄 [{src_path}] 不存在喵！")
        return None

    files = find_archives(src, failed_dir)
    exe = common_utils.SEVEN_ZIP_PATH if seven_zip is _AUTO else seven_zip
    mode = '完整（校驗每個檔案的 CRC）' if deep else '快速（只檢查壓縮包結構）'
    out(f"🔎 檢查 [{clean_str(str(src))}] 底下 {len(files)} 個壓縮包｜模式：{mode}")
    if not exe:
        non_zip = sum(1 for f in files if f.suffix.lower() != '.zip')
        if non_zip:
            out(f"⚠️ 找不到 7-Zip：{non_zip} 個 rar / 7z 會被跳過；zip 仍會用 Python 檢查")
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
        out(f"⏭️ {counts['skipped']} 個 rar / 7z 因為沒有 7-Zip 而沒有檢查")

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

    moved, errors = move_bad_to_failed(bad, failed_dir)
    summary['moved'], summary['errors'] = moved, errors
    out(f"📦 已把 {len(moved)} 個有問題的壓縮包搬到失敗區 [{clean_str(str(failed_dir))}]"
        "（旁邊有同名 .txt 說明原因）")
    for src_f, dst in moved[:20]:
        renamed = '' if dst.name == src_f.name else f"（同名已存在，改名為 {clean_str(dst.name)}）"
        out(f"   · {clean_str(src_f.name)}{renamed}")
    if len(moved) > 20:
        out(f"   … 另有 {len(moved) - 20} 個")
    for src_f, why in errors:
        out(f"   ⚠️ 搬移失敗 {clean_str(str(src_f))}: {clean_str(why)}")
    if moved:
        out("💡 排行榜快取不會自動更新；下次跑分析或選 [E] 追加解析後就會反映喵！")
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description='檢查來源收藏庫裡所有壓縮包的完整性，壞的搬到失敗區')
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
