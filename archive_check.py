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

進度檔（checkpoint，config.ARCHIVE_CHECK_CHECKPOINT_FILE）：
    * 檢查途中每完成 100 個、被 Ctrl+C 中斷、或整輪檢查完時，會把「已經確定的結果」（完整 / 有問題）
      寫進進度檔（Binary 格式）。判斷「還是同一個檔案」不只看大小：相對路徑 + 大小 + 修改時間 +
      內容指紋（檔頭與檔尾的雜湊；zip 的目錄與各內容物的 CRC 都在檔尾），見 config.ARCHIVE_CHECK_FINGERPRINT。下次啟動偵測到它，會詢問要不要從上次繼續：
      已檢查過、且檔案大小與修改時間都沒變的壓縮包直接沿用，不必重讀。
    * 只認同一個來源資料夾、同一種模式（完整 / 快速）的進度；不同就忽略。
    * 讀取錯誤、無法判斷的包不寫進進度檔（它們本來就該重試）。
    * 整輪檢查完、而且壞的都搬走了，進度檔就刪掉。預覽或取消搬移時會留著，
      下次可以直接沿用結果（不必重讀）再決定要不要搬。
    * 進度檔壞了或版本不對會被忽略，不會讓檢查失敗；最壞的情況只是多檢查一次。
"""
import argparse
import hashlib
import os
import pickle
import re
import subprocess
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from config import (
    SOURCE_DIR, FAILED_DIR, ARCHIVE_EXTENSIONS, ARCHIVE_CHECK_WORKERS, ARCHIVE_CHECK_CHECKPOINT_FILE,
    ARCHIVE_CHECK_FINGERPRINT,
)
import common_utils
from common_utils import clean_str

PROGRESS_EVERY = 100         # 每檢查幾個印一次進度
CHECKPOINT_EVERY = 100       # 每完成幾個存一次進度檔（每次都是整檔重寫；漏存的最壞後果只是多檢查幾個）
CHECKPOINT_VERSION = 3        # 3：記錄多了內容指紋，舊版進度檔不沿用
FINGERPRINT_HEAD = 16 * 1024  # 內容指紋：檔頭這麼多位元組…
FINGERPRINT_TAIL = 64 * 1024  # …加上檔尾這麼多（zip 的目錄與每個內容物的 CRC 都在檔尾）
BAD_LIST_MAX = 50            # 總結裡最多列出幾個有問題的檔名（其餘寫「另有 N 個」，完整名單看失敗區與 log）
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


# ================= 進度檔（checkpoint）=================
def _fingerprint(path, size):
    """內容指紋：大小 + 檔頭一小段 + 檔尾一小段的雜湊。小檔（不到頭尾加起來）等於整個檔案。"""
    h = hashlib.blake2b(digest_size=8)
    h.update(str(size).encode('ascii'))
    with open(path, 'rb') as fh:
        h.update(fh.read(FINGERPRINT_HEAD))
        if size > FINGERPRINT_HEAD:
            fh.seek(max(FINGERPRINT_HEAD, size - FINGERPRINT_TAIL))
            h.update(fh.read(FINGERPRINT_TAIL))
    return int.from_bytes(h.digest(), 'big')


def _file_sig(path):
    """用來判斷「還是不是同一個檔案」的簽章：(大小, 修改時間ns, 內容指紋)。

    關掉 ARCHIVE_CHECK_FINGERPRINT 時指紋是 None，比對時就只看大小與時間。
    讀不到檔案會丟 OSError，由呼叫端處理。
    """
    st = Path(path).stat()
    fp = _fingerprint(path, st.st_size) if ARCHIVE_CHECK_FINGERPRINT else None
    return (st.st_size, st.st_mtime_ns, fp)


def _sig_matches(entry, current):
    """進度檔裡的記錄與現在的檔案是同一個嗎。指紋開著時三項都要一樣（記錄裡沒指紋就不算）。"""
    if entry[0] != current[0] or entry[1] != current[1]:
        return False
    return current[2] is None or entry[2] == current[2]


def _rel_key(src, f):
    return Path(f).relative_to(src).as_posix()


def load_checkpoint(path=None):
    """讀進度檔；不存在、壞掉、版本不對都回傳 None（不能讓它害檢查跑不起來）。

    pickle.load 對壞檔可能丟各種例外（UnpicklingError、EOFError、AttributeError…），所以一律攔下來。
    這是自己寫的本機快取檔，與 file_hash_cache.bin 同一套做法。
    """
    path = Path(path or ARCHIVE_CHECK_CHECKPOINT_FILE)
    try:
        with open(path, 'rb') as fh:
            data = pickle.load(fh)
    except Exception:
        return None
    if (not isinstance(data, dict) or data.get('version') != CHECKPOINT_VERSION
            or not isinstance(data.get('entries'), dict)):
        return None
    return data


def save_checkpoint(data, path=None):
    """原子寫入：先寫暫存檔再換名，寫到一半被中斷也不會留下半個進度檔。失敗只是沒存到，不影響檢查。"""
    path = Path(path or ARCHIVE_CHECK_CHECKPOINT_FILE)
    tmp = Path(str(path) + '.tmp')
    try:
        with open(tmp, 'wb') as fh:
            pickle.dump(data, fh, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def clear_checkpoint(path=None):
    path = Path(path or ARCHIVE_CHECK_CHECKPOINT_FILE)
    for p in (path, Path(str(path) + '.tmp')):
        try:
            p.unlink()
        except OSError:
            pass


# 進度檔裡每個檔案的記錄刻意做得很小（收藏庫動輒數萬個，整檔重寫的成本跟大小成正比）：
#   完整 → (大小, 修改時間ns, 指紋)
#   有問題 → (大小, 修改時間ns, 指紋, kind, [(內容物, 原因), ...], err, reason)
def _entry_from_result(r, sig):
    """只有確定的結果（完整 / 有問題）才記；讀取錯誤、無法判斷、跳過的都該重試。"""
    if r['status'] == 'ok':
        return (sig[0], sig[1], sig[2])
    if r['status'] == 'bad':
        return (sig[0], sig[1], sig[2], r['kind'], [tuple(m) for m in r['members']], r['err'], r['reason'])
    return None


def _result_from_entry(entry, path):
    if len(entry) == 3:
        return {'status': 'ok', 'kind': None, 'members': [], 'err': '', 'reason': '', 'path': path}
    _size, _mtime, _fp, kind, members, err, reason = entry
    return {'status': 'bad', 'kind': kind, 'members': [tuple(m) for m in members],
            'err': err, 'reason': reason, 'path': path}


def split_by_checkpoint(files, src, deep, checkpoint):
    """依進度檔把檔案分成 (可沿用的結果, 還要檢查的檔案)。來源或模式不同、檔案有變動的都要重檢。"""
    if not checkpoint or checkpoint.get('deep') != bool(deep):
        return [], list(files)
    try:
        if Path(checkpoint.get('src', '')).resolve() != Path(src).resolve():
            return [], list(files)
    except OSError:
        return [], list(files)
    reused, todo = [], []
    entries = checkpoint['entries']
    for f in files:
        entry = entries.get(_rel_key(src, f))
        try:
            same = (isinstance(entry, tuple) and len(entry) in (3, 7)
                    and _sig_matches(entry, _file_sig(f)))
        except OSError:
            same = False
        if same:
            reused.append(_result_from_entry(entry, f))
        else:
            todo.append(f)
    return reused, todo


def ask_resume(info, ask=input):
    """問使用者要不要從上次的進度繼續；預設（Enter）繼續。"""
    when = time.strftime('%Y-%m-%d %H:%M', time.localtime(info['updated'])) if info.get('updated') else '?'
    print(f"📌 發現上次的檢查進度（{when}）：已有 {info['reused']} 個壓縮包的結果可以沿用"
          f"（其中 {info['bad']} 個有問題），還要檢查 {info['todo']} 個")
    return ask("❓ 從上次的進度繼續嗎？(Y/n，n = 丟掉進度、全部重新檢查): ").strip().lower() != 'n'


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


def _inspect_job(f, deep, seven_zip):
    """在工作執行緒裡先量簽章、再檢查：簽章是「檢查之前」的檔案狀態，
    檢查途中檔案若被改動，下次比對就會不符而重檢，方向是安全的。"""
    try:
        sig = _file_sig(f)
    except OSError:
        sig = None
    r = inspect_archive(f, deep, seven_zip)
    r['sig'] = sig
    return r


def run_check(files, deep=True, workers=None, seven_zip=_AUTO, progress=print,
              on_result=None, state=None):
    """檢查一批壓縮包，回傳 [inspect_archive 的結果 + 'path', ...]（依輸入順序）。

    on_result：每完成一個就呼叫 on_result(結果)（進度檔靠它累積）。
    Ctrl+C 會停止後續檢查，回傳已完成的部分，並在 state 裡標 state['interrupted'] = True。
    """
    workers = max(1, workers or ARCHIVE_CHECK_WORKERS)
    results = {}
    total = len(files)
    done = 0
    pool = ThreadPoolExecutor(max_workers=workers)
    futures = {}
    try:
        futures = {pool.submit(_inspect_job, f, deep, seven_zip): f for f in files}
        for fut in as_completed(futures):
            f = futures[fut]
            try:
                r = fut.result()
            except Exception as e:           # 檢查本身出意外：不能當成壞檔，也不能拖垮整批
                r = _result('unsure', reason=f"檢查時發生例外: {type(e).__name__}: {_short(e)}")
            r['path'] = f
            results[f] = r
            done += 1
            if on_result is not None:
                on_result(r)
            if r['status'] == 'bad':
                progress(f"   ❌ {clean_str(str(f))}\n      └─ {clean_str(r['reason'])}")
            if done % PROGRESS_EVERY == 0 and done != total:
                progress(f"   … 已檢查 {done} / {total}")
    except KeyboardInterrupt:
        if state is not None:
            state['interrupted'] = True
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


class _Checkpointer:
    """累積確定的結果，每完成 CHECKPOINT_EVERY 個寫一次進度檔。"""

    def __init__(self, src, deep, total, entries, started=None):
        self.src = Path(src)            # 算相對路徑一律用呼叫端給的這個，與 find_archives 走出來的路徑同一基準
        self.data = {'version': CHECKPOINT_VERSION, 'src': str(self.src.resolve()), 'deep': bool(deep),
                     'started': started or time.time(), 'updated': time.time(), 'complete': False,
                     'total': total, 'entries': entries}
        self.since_save = 0

    def add(self, r):
        sig = r.get('sig')
        if sig is None and r['status'] in ('ok', 'bad'):
            try:
                sig = _file_sig(r['path'])
            except OSError:
                return                  # 檢查完的瞬間檔案不見了：不記
        entry = _entry_from_result(r, sig) if sig is not None else None
        if entry is not None:
            self.data['entries'][_rel_key(self.src, r['path'])] = entry
        self.since_save += 1
        if self.since_save >= CHECKPOINT_EVERY:
            self.save()

    def save(self, complete=None):
        if complete is not None:
            self.data['complete'] = complete
        self.data['updated'] = time.time()
        save_checkpoint(self.data)
        self.since_save = 0


def check_library(src_path, deep=True, confirm=None, dry_run=False, seven_zip=_AUTO,
                  workers=None, out=print, resume=True):
    """檢查整個來源收藏庫，壞的搬到失敗區。回傳 dict 摘要（方便測試與呼叫端使用）。

    confirm：搬移前的確認函式 confirm(bad_count) -> bool；None 表示不問直接搬。
    dry_run：只檢查、列出，不搬任何東西。
    resume ：發現上次的進度檔時要不要接續。True / False，或函式 resume(info) -> bool
             （info 有 reused / bad / todo / updated，供詢問用）。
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
        return {'total': 0, 'counts': summarize([]), 'moved': [], 'errors': [], 'results': [],
                'interrupted': False}

    # ---- 進度檔：有就詢問是否接續 ----
    checkpoint = load_checkpoint()
    reused, todo = split_by_checkpoint(files, src, deep, checkpoint)
    started = None
    entries = {}
    if reused:
        info = {'reused': len(reused), 'bad': sum(1 for r in reused if r['status'] == 'bad'),
                'todo': len(todo), 'updated': checkpoint.get('updated')}
        use = resume(info) if callable(resume) else bool(resume)
        if use:
            started = checkpoint.get('started')
            entries = {k: v for k, v in checkpoint['entries'].items()}
            out(f"⏩ 從上次的進度繼續：沿用 {len(reused)} 個結果，這輪檢查 {len(todo)} 個")
        else:
            reused, todo = [], list(files)
            clear_checkpoint()
            out("🗑️ 已丟掉上次的進度，全部重新檢查")
    elif checkpoint is not None and checkpoint.get('entries'):
        out("ℹ️ 偵測到進度檔，但它屬於不同的來源資料夾或檢查模式（或檔案都已變動），不能接續；本輪會覆蓋它")

    saver = _Checkpointer(src, deep, len(files), entries, started)
    state = {}
    new_results = []
    try:
        new_results = run_check(todo, deep, workers, seven_zip, out, on_result=saver.add, state=state)
    finally:
        saver.save(complete=False)

    by_path = {r['path']: r for r in reused + new_results}
    results = [by_path[f] for f in files if f in by_path]
    counts = summarize(results)
    bad = [r for r in results if r['status'] == 'bad']

    out("\n" + "-" * 65)
    out(f"📊 檢查了 {len(results)} 個：完整 {counts['ok']}｜有問題 {counts['bad']}"
        f"｜讀取錯誤 {counts['unreadable']}｜無法判斷 {counts['unsure']}｜跳過 {counts['skipped']}")
    if bad:
        # 沿用進度檔的結果時，壞檔不是這輪才檢查出來的，檢查途中不會印它們，所以總結要完整列一次
        out(f"❌ 有問題的壓縮包（{len(bad)} 個，路徑相對於來源資料夾）：")
        for r in bad[:BAD_LIST_MAX]:
            out(f"   · {clean_str(_rel_key(src, r['path']))}  →  {clean_str(r['reason'])}")
        if len(bad) > BAD_LIST_MAX:
            out(f"   … 另有 {len(bad) - BAD_LIST_MAX} 個")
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
               'results': results, 'interrupted': bool(state.get('interrupted'))}

    if summary['interrupted']:
        out(f"💾 進度已存到 [{ARCHIVE_CHECK_CHECKPOINT_FILE}]（已有 {len(saver.data['entries'])} 個確定的結果）。"
            "下次再開始檢查時，會問你要不要從這裡繼續喵！")
        return summary
    saver.save(complete=True)

    if not bad:
        out("✅ 沒有發現有問題的壓縮包喵！")
        if not (counts['unreadable'] or counts['unsure']):
            clear_checkpoint()
        return summary
    if dry_run:
        out(f"👀 預覽模式：發現 {len(bad)} 個有問題的壓縮包，沒有搬動任何檔案")
        out("💾 檢查結果已存在進度檔裡；下次檢查選「繼續」就能直接沿用（不必重讀），再決定要不要搬")
        return summary
    if confirm is not None and not confirm(len(bad)):
        out("💡 已取消，沒有搬動任何檔案喵！")
        out("💾 檢查結果已存在進度檔裡；下次檢查選「繼續」就能直接沿用（不必重讀）")
        return summary

    out(f"\n📦 開始把 {len(bad)} 個有問題的壓縮包搬到失敗區 [{clean_str(str(FAILED_DIR))}]：")
    moved, errors = move_bad_to_failed(bad)
    summary['moved'], summary['errors'] = moved, errors
    out(f"✅ 已搬 {len(moved)} 個到失敗區（每個旁邊有同名 .txt log 記錄原因）")
    for src_f, why in errors:
        out(f"   ⚠️ {clean_str(str(src_f))}: {clean_str(why)}")
    if moved:
        out("💡 排行榜快取不會自動更新；下次跑分析或選 [E] 追加解析後就會反映喵！")
    # 壞的都搬走了就沒有需要接續的東西；有搬失敗的就留著，下次還能沿用
    if not errors and not (counts['unreadable'] or counts['unsure']):
        clear_checkpoint()
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description='檢查來源收藏庫裡所有壓縮包的完整性，壞的搬到失敗區並留 log')
    parser.add_argument('--quick', action='store_true', help='快速模式：只檢查壓縮包結構，不校驗內容')
    parser.add_argument('--yes', action='store_true', help='發現問題時不再詢問，直接搬')
    parser.add_argument('--dry-run', action='store_true', help='只檢查與列出，不搬任何檔案')
    parser.add_argument('--src', default=None, help=f'要檢查的資料夾（預設 {SOURCE_DIR}）')
    parser.add_argument('--resume', action='store_true', help='發現上次的進度檔就直接接續，不詢問')
    parser.add_argument('--fresh', action='store_true', help='忽略並刪掉上次的進度檔，全部重新檢查')
    parser.add_argument('--workers', type=int, default=None,
                        help=f'同時檢查幾個包（預設取 config.ARCHIVE_CHECK_WORKERS = {ARCHIVE_CHECK_WORKERS}）。'
                             '機械硬碟或網路碟建議 1~2，SSD 可以調高')
    args = parser.parse_args(argv)

    def confirm(n):
        if args.yes:
            return True
        return input(f"❓ 要把這 {n} 個有問題的壓縮包搬到失敗區 [{FAILED_DIR}] 嗎？(Y/n): ").strip().lower() != 'n'

    if args.fresh:
        clear_checkpoint()
        resume = False
    elif args.resume or args.yes:
        resume = True
    else:
        def resume(info):
            return ask_resume(info, input)

    result = check_library(args.src or SOURCE_DIR, deep=not args.quick, confirm=confirm,
                           dry_run=args.dry_run, workers=args.workers, resume=resume)
    return 1 if result is None else 0


if __name__ == '__main__':
    sys.exit(main())
