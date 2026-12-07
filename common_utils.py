"""共用工具函式

檔名清洗、標籤解析、各式快取讀寫，以及「只讀檔頭精算 PNG 佔比」等
三個階段腳本共用的邏輯都集中在這裡。設定值一律從 config 匯入喵！
"""
import hashlib
import json
import os
import pickle
import re
import shutil
import subprocess
import zipfile
from pathlib import Path

from config import (
    LOG_FILE, TARGETS_CACHE, HASH_CACHE_FILE,
    MIN_SINGLE_PNG_KB, POSSIBLE_7Z_PATHS, IGNORED_TAG_KEYS,
    IGNORED_TAG_PATTERNS, TAG_SEPARATORS,
    JPEG_EXTENSIONS, JPEG_LARGE_KB, TARGET_PNG_RATIO, JPEG_PROBLEM_RATIO,
    JPEG_OPTIMIZED_SAMPLE_COUNT, LOWGAIN_FLAG_FILE, MANUAL_TAG_FILE,
    TAG_RULE_FILE,
    QUALITY, JPEG_TARGET_QUALITY, JPEG_FLAT_QUALITY, JPEG_FLAT_COLOR_RATIO,
    JPEG_TARGET_SUBSAMPLING, MIN_ARCHIVE_SAVING_RATIO,
)


# Windows 檔名可能含有落單的 surrogate（例如 '\udef3'，來自無法解碼的位元組）。
# 用一般 utf-8 寫檔會直接丟例外整批寫入失敗；errors='ignore' 則會默默把字元吃掉，
# 讓存回去的檔名對不上真正的檔案。surrogatepass 能原樣寫出、原樣讀回，
# 標籤在快取來回一趟之後才還對得上原始檔名。
TEXT_IO = dict(encoding='utf-8', errors='surrogatepass')


# ================= 字串 / 格式化 =================
def clean_str(s):
    """把 Windows 檔名裡的 surrogate 亂碼字元換成 '?'，避免 print 崩潰。"""
    if not isinstance(s, str):
        return s
    return ''.join(c if not (0xD800 <= ord(c) <= 0xDFFF) else '?' for c in s)


def format_mb_or_gb(mb_value):
    """數值 >= 1024 MB 時自動改用 GB 顯示。"""
    if mb_value >= 1024:
        return f"{mb_value / 1024:.2f} GB"
    return f"{mb_value:.1f} MB"


# 先把忽略清單正規化成小寫，讓比對大小寫無關
# （config 裡不論寫 'Uncensored' 還 'uncensored'、'AI生成' 都能命中）
_IGNORED_TAG_KEYS_LOWER = {k.lower() for k in IGNORED_TAG_KEYS}

# 樣式比對（[Part 2] 這類序號）與複合標籤拆解用的分隔符，都先編譯好重複使用
_IGNORED_TAG_PATTERN = re.compile(
    '^(?:' + '|'.join(IGNORED_TAG_PATTERNS) + ')$', re.IGNORECASE
) if IGNORED_TAG_PATTERNS else None
_TAG_SPLIT_RE = re.compile(TAG_SEPARATORS)       # 把一個括號拆成多個標籤


def is_noise_tag(tag):
    """單一標籤是不是雜訊：對得上忽略清單，或長得像 [Part 2] 這種分卷序號。

    標籤本來就是一個括號一個（[Part 2] [Extra] 是分開的兩個），
    所以整串比對就夠。刻意不拆詞——拆了會把 'Extra Kurohime' 這種名字誤判成雜訊。
    """
    t = tag.strip()
    if not t:
        return True
    if t.lower() in _IGNORED_TAG_KEYS_LOWER:
        return True
    return bool(_IGNORED_TAG_PATTERN and _IGNORED_TAG_PATTERN.match(t))


# ================= 手動標籤（檔名 → 額外標籤）=================
# 檔名裡找不到標籤的包，可以在搬移工具裡用關鍵字把它們掛成同一個標籤。
# 只記在 MANUAL_TAG_FILE，不改檔名，所以壓縮包的快取與修改時間都不受影響。
_manual_tags_raw = None      # 檔案原樣（保留檔名大小寫，方便人工檢視編輯）
_manual_tags_index = None    # 小寫檔名 → 標籤清單，查詢用


def load_manual_tags(force=False):
    """讀取手動標籤對照表；force=True 可在外部改過檔案後重讀。"""
    global _manual_tags_raw, _manual_tags_index
    if _manual_tags_raw is None or force:
        data = {}
        if os.path.exists(MANUAL_TAG_FILE):
            try:
                with open(MANUAL_TAG_FILE, 'r', **TEXT_IO) as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    data = {k: [str(t) for t in v]
                            for k, v in loaded.items() if isinstance(v, list)}
            except Exception as e:
                print(f"⚠️ 手動標籤讀取失敗: {e}")
        _manual_tags_raw = data
        _manual_tags_index = {k.lower(): v for k, v in data.items()}
    return _manual_tags_raw


def save_manual_tags(mapping):
    """寫回手動標籤對照表，並同步記憶體索引。"""
    global _manual_tags_raw, _manual_tags_index
    try:
        with open(MANUAL_TAG_FILE, 'w', **TEXT_IO) as f:
            json.dump(mapping, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"⚠️ 手動標籤寫入失敗: {e}")
        return False
    _manual_tags_raw = dict(mapping)
    _manual_tags_index = {k.lower(): v for k, v in mapping.items()}
    return True


def manual_tags_for(filename):
    """這個檔名被手動掛了哪些標籤。"""
    load_manual_tags()
    return _manual_tags_index.get(filename.lower(), [])


def add_manual_tags(filenames, tag):
    """把同一個標籤掛到多個檔名上，回傳實際變動的筆數。

    一個檔案只會有一個手動標籤：重新標記是「取代」不是「疊加」。疊加的話，
    先標 tako 再標 ABCDE 的檔案會同時出現在兩個排行項目底下、被算兩次，
    也就不是「收攏成同一個排序標籤」了；而且沒有移除標籤的功能，標錯就改不回來。
    已經是這個標籤的檔案不算變動（重複標記是 no-op）。
    """
    tag = tag.strip()
    if not tag:
        return 0

    mapping = dict(load_manual_tags())
    lower_index = {k.lower(): k for k in mapping}
    changed = 0
    for name in filenames:
        key = lower_index.get(name.lower(), name)
        existing = mapping.get(key, [])
        if len(existing) == 1 and existing[0].lower() == tag.lower():
            continue
        mapping[key] = [tag]
        lower_index[key.lower()] = key
        changed += 1

    if changed and not save_manual_tags(mapping):
        return 0
    return changed


# ================= 無標籤檔案的切割規則 =================
# 檔名裡找不到標籤時，用「分隔符 + 第幾段」切出一個標籤（ABC-BBB-CC.zip → ABC）。
# 只有切出來的結果在 accepted 清單裡才算數——那份清單是使用者在選單上挑過的，
# 沒挑過的（日期、流水號那種）就維持無標籤，不會自己跑到排行榜上。
DEFAULT_TAG_RULE = {'separator': '-', 'field': 1, 'accepted': []}
_tag_rule_cache = None


def load_tag_rule(force=False):
    """讀取切割規則；讀不到就回傳預設值。"""
    global _tag_rule_cache
    if _tag_rule_cache is None or force:
        rule = dict(DEFAULT_TAG_RULE)
        if os.path.exists(TAG_RULE_FILE):
            try:
                with open(TAG_RULE_FILE, 'r', **TEXT_IO) as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    sep = loaded.get('separator')
                    field = loaded.get('field')
                    accepted = loaded.get('accepted')
                    if isinstance(sep, str) and sep:
                        rule['separator'] = sep
                    if isinstance(field, int) and field >= 1:
                        rule['field'] = field
                    if isinstance(accepted, list):
                        rule['accepted'] = [str(a) for a in accepted]
            except Exception as e:
                print(f"⚠️ 切割規則讀取失敗: {e}")
        _tag_rule_cache = rule
    return _tag_rule_cache


def save_tag_rule(rule):
    """寫回切割規則，並同步記憶體快取。"""
    global _tag_rule_cache
    try:
        with open(TAG_RULE_FILE, 'w', **TEXT_IO) as f:
            json.dump(rule, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"⚠️ 切割規則寫入失敗: {e}")
        return False
    _tag_rule_cache = dict(rule)
    return True


def rule_tag_from_name(filename, separator, field):
    """依「分隔符 + 第幾段」從檔名切出標籤；切不出來回傳空字串。

    檔名裡沒有這個分隔符就當規則不適用——否則每個檔案都會變成自己的標籤，
    排行榜會被一堆只有一個檔案的項目淹掉。
    """
    stem = Path(filename).stem
    if not separator or separator not in stem:
        return ''
    parts = [p.strip() for p in stem.split(separator)]
    if field < 1 or field > len(parts):
        return ''
    return parts[field - 1]


def accepted_rule_tag_for(filename):
    """這個檔名用規則切出來的標籤，且必須是使用者採用過的才回傳。"""
    rule = load_tag_rule()
    accepted = rule.get('accepted') or []
    if not accepted:
        return ''
    tag = rule_tag_from_name(filename, rule['separator'], rule['field'])
    if not tag:
        return ''
    for a in accepted:
        if a.lower() == tag.lower():
            return a
    return ''


def extract_all_tags(filename):
    """從檔名的 []【】()（） 括號中抓出標籤，並濾掉雜訊關鍵字（大小寫無關）。

    手動標籤優先且「取代」檔名推出來的標籤：被手動掛過的檔案完全以對照表為準。
    不取代的話，[tako123] aa.zip 會同時掛在 tako123 與 tako 兩個排行項目底下，
    就沒辦法把搜到的檔案真的收攏成同一個排序標籤。
    """
    manual = []
    manual_seen = set()
    for t in manual_tags_for(filename):
        t_str = t.strip()
        if t_str and t_str.lower() not in manual_seen:
            manual_seen.add(t_str.lower())
            manual.append(t_str)
    if manual:
        return manual

    raw_tags = re.findall(r'[\[【\(\（]\s*([^\]】\)\）]+?)\s*[\]】\)\）]', filename)
    clean_tags = []
    seen = set()
    for raw in raw_tags:
        # 一個括號可能裝了好幾個標籤（[A ⧸ B]），拆開後逐一判斷
        for t in _TAG_SPLIT_RE.split(raw):
            t_str = t.strip()
            if not t_str or is_noise_tag(t_str):
                continue
            # 同一個檔名重複出現的標籤只留一次，免得統計被重複計算
            if t_str.lower() in seen:
                continue
            seen.add(t_str.lower())
            clean_tags.append(t_str)

    # 檔名裡找不到標籤時，才輪到切割規則；而且只認使用者採用過的結果
    if not clean_tags:
        auto = accepted_rule_tag_for(filename)
        if auto:
            clean_tags.append(auto)

    return clean_tags


# ================= Binary Hash 快取 =================
def get_file_hash_key(file_path):
    """以「檔名 + 大小 + 修改時間」產生唯一 key，用來辨識檔案是否變動。"""
    try:
        stat = file_path.stat()
        raw_key = f"{file_path.name}_{stat.st_size}_{stat.st_mtime}"
        return hashlib.md5(raw_key.encode('utf-8', errors='ignore')).hexdigest()
    except Exception:
        return None


def load_hash_cache():
    """讀取 pickle 格式的 PNG 佔比快取；失敗則回傳空 dict。"""
    if os.path.exists(HASH_CACHE_FILE):
        try:
            with open(HASH_CACHE_FILE, 'rb') as f:
                return pickle.load(f)
        except Exception:
            pass
    return {}


def save_hash_cache(cache_data):
    """把 PNG 佔比快取寫回磁碟（失敗時靜默略過）。"""
    try:
        with open(HASH_CACHE_FILE, 'wb') as f:
            pickle.dump(cache_data, f, protocol=pickle.HIGHEST_PROTOCOL)
    except Exception:
        pass


# ================= 無 PNG 黑名單 =================
def load_processed_files(log_file=LOG_FILE):
    """讀取「確認無 PNG」黑名單，回傳小寫檔名集合。"""
    processed = set()
    if os.path.exists(log_file):
        try:
            with open(log_file, 'r', **TEXT_IO) as f:
                for line in f:
                    line_clean = line.strip().lower()
                    if line_clean:
                        processed.add(line_clean)
        except Exception:
            pass
    return processed


def save_clean_file(filename, log_file=LOG_FILE):
    """把一個確認無 PNG 的檔名追加到黑名單。"""
    try:
        with open(log_file, 'a', **TEXT_IO) as f:
            f.write(f"{filename}\n")
    except Exception:
        pass


# ================= 排行榜快取 =================
def load_targets_cache(cache_file=TARGETS_CACHE):
    """讀取 analysis.py 產出的排行榜 JSON 快取。"""
    if os.path.exists(cache_file):
        try:
            with open(cache_file, 'r', **TEXT_IO) as f:
                return json.load(f)
        except Exception as e:
            print(f"⚠️ 快取讀取失敗: {e}")
    return []


# ================= 「效率不足」標記 =================
def settings_signature():
    """把會影響「能省多少」的設定編成簽章。

    任一設定改變 → 舊標記自動失效重評，不必手動清，
    免得又出現「調了門檻卻沒生效」的困惑。
    """
    return (f"q{QUALITY}|tq{JPEG_TARGET_QUALITY}|fq{JPEG_FLAT_QUALITY}"
            f"|fr{JPEG_FLAT_COLOR_RATIO}|sub{JPEG_TARGET_SUBSAMPLING}"
            f"|min{MIN_ARCHIVE_SAVING_RATIO}")


def load_lowgain_flags():
    """讀取「省太少而放棄」的標記；設定簽章不符的項目直接丟棄。"""
    if not os.path.exists(LOWGAIN_FLAG_FILE):
        return {}
    try:
        with open(LOWGAIN_FLAG_FILE, 'r', **TEXT_IO) as f:
            raw = json.load(f)
    except Exception:
        return {}

    sig = settings_signature()
    kept = {k: v for k, v in raw.items() if v.get('sig') == sig}
    dropped = len(raw) - len(kept)
    if dropped:
        print(f"♻️ 設定已變更，{dropped} 筆舊標記失效，這些壓縮包將重新評估喵！")
    return kept


def save_lowgain_flags(flags):
    """把標記寫回磁碟（失敗時靜默略過，不影響主流程）。"""
    try:
        with open(LOWGAIN_FLAG_FILE, 'w', **TEXT_IO) as f:
            json.dump(flags, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"⚠️ 標記寫入失敗: {e}")


def flag_key(archive_path):
    """以「檔名+大小+時間」當標記 key：檔案一旦變動，標記自然失效。"""
    return get_file_hash_key(Path(archive_path))



# ================= 7-Zip 定位 =================
def find_7z():
    """依 POSSIBLE_7Z_PATHS 逐一尋找 7z 執行檔，找不到回傳 None。"""
    for p in POSSIBLE_7Z_PATHS:
        if os.path.exists(p) or shutil.which(p):
            return p
    return None


SEVEN_ZIP_PATH = find_7z()


def list_7z_entries(archive_path, seven_zip=None, timeout=120):
    """用 `7z l -slt` 列出壓縮包裡的檔案（不含資料夾）與解壓後大小。

    回傳 {'entries': [(成員路徑, 大小), ...], 'solid': bool}；7-Zip 不存在、
    打不開或逾時就回傳 None。-slt 是「一個成員一個區塊」的格式，檔名有空白、
    括號、非 ASCII 都不會被切壞，比解析固定欄位的表格可靠。
    """
    exe = seven_zip or SEVEN_ZIP_PATH
    if not exe:
        return None
    try:
        res = subprocess.run([exe, "l", "-slt", str(archive_path)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             stdin=subprocess.DEVNULL, text=True, errors='replace',
                             timeout=timeout)
    except Exception:
        return None
    if res.returncode != 0:
        return None

    entries, solid, in_entries, block = [], False, False, {}

    def flush():
        path = block.get('Path')
        if path is None:
            return
        if 'Folder' in block:                 # 有 Folder 欄就以它為準
            is_dir = block['Folder'].strip() == '+'
        else:                                 # 7z 格式沒有 Folder 欄，改看屬性的第一個字
            attrs = block.get('Attributes', '').split()
            is_dir = bool(attrs) and attrs[0].upper().startswith('D')
        if not is_dir:
            try:
                entries.append((path, int(block.get('Size', '0') or 0)))
            except ValueError:
                pass

    for raw in res.stdout.splitlines():
        line = raw.rstrip()
        if not in_entries:
            if line.startswith('Solid = '):
                solid = line[8:].strip() == '+'
            if line.startswith('----------'):     # 這行之後才是各個成員，之前是壓縮包本身的資訊
                in_entries = True
            continue
        if line == '':
            flush()
            block = {}
        elif ' = ' in line:
            key, _, value = line.partition(' = ')
            block[key] = value
    flush()
    return {'entries': entries, 'solid': solid}


# ================= 壓縮包影像帳（核心）=================
# 快取簽章：把「格式版本 + 會影響統計結果的門檻」一起編進 key。
# 任一門檻改變（例如調整 JPEG_LARGE_KB / MIN_SINGLE_PNG_KB）時，舊快取自動
# 失效重算，不需手動清快取。
_STATS_CACHE_VERSION = f"4|png{MIN_SINGLE_PNG_KB}|jpg{JPEG_LARGE_KB}|s{JPEG_OPTIMIZED_SAMPLE_COUNT}"


def _sample_zip_jpgs_optimized(zf, jpg_entries):
    """抽樣 zip 內最大的幾張 JPG，判斷是否『已經最佳化、再處理也省不了』。

    只讀每張圖的檔頭（不解出整張圖），交給 jpeg_inspector 判定。
    回傳 True 代表抽樣到的每一張都不需要修正。
    無法判定（讀不到、沒有可抽樣的圖）時回傳 False，採保守作法。
    """
    if not jpg_entries:
        return False

    # 延遲匯入避免模組循環相依（jpeg_inspector 只依賴 config）
    from jpeg_inspector import inspect_jpeg_stream, classify_jpeg

    picked = sorted(jpg_entries, key=lambda it: it.file_size, reverse=True)
    picked = picked[:max(1, JPEG_OPTIMIZED_SAMPLE_COUNT)]

    checked = 0
    for item in picked:
        try:
            with zf.open(item, 'r') as fp:
                report = inspect_jpeg_stream(fp)
        except Exception:
            return False
        if not report:
            return False
        if classify_jpeg(report)['needs_fix']:
            return False
        checked += 1

    return checked > 0


def zip_has_work(file_path):
    """不解壓，只讀檔頭快速判斷這個 zip 還有沒有可瘦身的內容。

    回傳 True=有事可做 / False=已經處理過 / None=無法判斷（呼叫端應保守繼續）。
    解壓一個 250MB 的包要 2.6 秒，這裡只要約 2ms，差三個數量級。
    """
    if file_path.suffix.lower() != '.zip':
        return None
    try:
        with zipfile.ZipFile(file_path, 'r') as zf:
            jpg_entries = []
            for item in zf.infolist():
                if item.is_dir():
                    continue
                name = item.filename.lower()
                if name.endswith('.png'):
                    return True          # 有 PNG 就一定有得轉
                if name.endswith(JPEG_EXTENSIONS):
                    jpg_entries.append(item)

            if not jpg_entries:
                return False             # 既沒 PNG 也沒 JPG
            return not _sample_zip_jpgs_optimized(zf, jpg_entries)
    except Exception:
        return None


def has_cached_stats(file_path, hash_cache):
    """快取裡是否已有這個檔案可用的統計（版本相符）。

    用來在開工前先算出「這輪有多少筆要更新」，不必真的去開檔。
    """
    key = get_file_hash_key(file_path)
    if not key or key not in hash_cache:
        return False
    return hash_cache[key].get('v') == _STATS_CACHE_VERSION


def get_archive_image_stats(file_path, hash_cache, cache_only=False):
    """只讀壓縮檔的檔頭清單，統計 PNG / JPG 容量帳。

    zip 直接用 Python zipfile 讀，其餘格式呼叫 7-Zip 列出清單解析。
    命中快取（且版本相符）則直接回傳，不重複掃描。

    cache_only=True 表示「只吃快取、不開新檔」：快取沒有現成資料就回傳
    (None, False)。給排行榜用——掃描量已達上限時，快取裡已知的包仍然免費可用。

    回傳: (stats: dict 或 None, 是否為本次全新解析)
      stats 內含 success / total_bytes / png_bytes / jpg_bytes / large_jpg_bytes
      - png_bytes：只計單張 >= MIN_SINGLE_PNG_KB 的 PNG
      - large_jpg_bytes：只計單張 >= JPEG_LARGE_KB 的 JPG（過大候選）
    """
    hash_key = get_file_hash_key(file_path)
    if hash_key and hash_key in hash_cache:
        cached = hash_cache[hash_key]
        if cached.get('v') == _STATS_CACHE_VERSION:
            return cached, False

    if cache_only:
        return None, False

    ext = file_path.suffix.lower()
    min_png_bytes = MIN_SINGLE_PNG_KB * 1024
    large_jpg_bytes_th = JPEG_LARGE_KB * 1024
    acc = {'total': 0, 'png': 0, 'jpg': 0, 'large_jpg': 0}
    is_success = False

    def account(name_lower, size):
        acc['total'] += size
        if name_lower.endswith('.png'):
            if size >= min_png_bytes:
                acc['png'] += size
        elif name_lower.endswith(JPEG_EXTENSIONS):
            acc['jpg'] += size
            if size >= large_jpg_bytes_th:
                acc['large_jpg'] += size

    jpg_optimized = False
    if ext == '.zip':
        try:
            with zipfile.ZipFile(file_path, 'r') as zf:
                jpg_entries = []
                for item in zf.infolist():
                    if item.is_dir():
                        continue
                    name_lower = item.filename.lower()
                    account(name_lower, item.file_size)
                    if (name_lower.endswith(JPEG_EXTENSIONS)
                            and item.file_size >= large_jpg_bytes_th):
                        jpg_entries.append(item)
                # 抽樣判斷這包的 JPG 是否已最佳化（resize 產物一律是 zip）
                jpg_optimized = _sample_zip_jpgs_optimized(zf, jpg_entries)
            is_success = True
        except Exception:
            is_success = False
    elif SEVEN_ZIP_PATH:
        try:
            cmd = [SEVEN_ZIP_PATH, "l", str(file_path)]
            res = subprocess.run(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, errors='ignore', timeout=10,
            )

            line_pattern = re.compile(
                r'^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\s+([D\.A-Z\?\*]{5})\s+(\d+)',
                re.IGNORECASE,
            )

            for line in res.stdout.splitlines():
                line_str = line.strip()
                match = line_pattern.match(line_str)
                if not match:
                    continue

                attr, size_str = match.group(1), match.group(2)
                if 'D' in attr.upper():   # 跳過資料夾項目
                    continue
                # 7-Zip 清單的檔名在行尾，直接用整行小寫比對副檔名
                account(line_str.lower(), int(size_str))
            is_success = True
        except Exception:
            is_success = False

    stats = {
        'v': _STATS_CACHE_VERSION,
        'filename': file_path.name,
        'success': is_success,
        'total_bytes': acc['total'],
        'png_bytes': acc['png'],
        'jpg_bytes': acc['jpg'],
        'large_jpg_bytes': acc['large_jpg'],
        'jpg_optimized': jpg_optimized,
    }
    if hash_key and is_success:
        hash_cache[hash_key] = stats

    return stats, True


def stats_png_ratio(stats):
    """由 stats 算 PNG 容量佔比。"""
    total = stats['total_bytes']
    return (stats['png_bytes'] / total) if (total > 0 and stats['success']) else 0.0


def stats_large_jpg_ratio(stats):
    """由 stats 算『過大 JPG』容量佔比（問題包指標）。"""
    total = stats['total_bytes']
    return (stats['large_jpg_bytes'] / total) if (total > 0 and stats['success']) else 0.0


def is_slim_target(stats):
    """統一的『值得瘦身』判準：達標 PNG 佔比，或過大 JPG 佔比達門檻。

    analysis / moveToResize / 關鍵字搜尋共用同一判準，避免 JPG 包在中途被濾掉。
    若抽樣顯示這包的 JPG 已最佳化，且沒有可轉的 PNG，則視為已處理完畢、不再列入。
    """
    if not stats['success']:
        return False

    has_png = stats_png_ratio(stats) >= TARGET_PNG_RATIO
    if has_png:
        return True

    # 沒有可轉的 PNG，且 JPG 抽樣判定已最佳化 → 再跑也省不了，直接排除
    if stats.get('jpg_optimized'):
        return False

    return stats_large_jpg_ratio(stats) >= JPEG_PROBLEM_RATIO


def get_png_ratio_with_cache(file_path, hash_cache, min_single_kb=MIN_SINGLE_PNG_KB):
    """相容包裝：沿用舊介面回傳 (png 佔比, 是否成功, 是否為本次全新解析)。"""
    stats, is_new = get_archive_image_stats(file_path, hash_cache)
    return stats_png_ratio(stats), stats['success'], is_new


# ================= 檔名防撞 =================
def get_safe_failed_destination(base, name):
    """失敗區的目標路徑：壓縮包本身與它的說明檔（<檔名>.txt）都不能撞名。

    只防壓縮包撞名還不夠：失敗區裡若留著舊的 x.zip.txt（壓縮包已被人搬走或刪掉），
    新搬進來的 x.zip 配上的說明檔就會把舊的蓋掉。兩個都沒被占用的名字才可用，
    否則依 get_safe_destination 的同一種格式加 (1)(2) 序號。
    """
    base = Path(base)
    first = base / name
    cand, counter = first, 0
    while cand.exists() or Path(str(cand) + '.txt').exists():
        counter += 1
        cand = base / f"{first.stem} ({counter}){first.suffix}"
    return cand


def get_safe_destination(target_path):
    """目標路徑已存在時，自動補上 (1)(2)... 序號避免覆蓋。"""
    if not target_path.exists():
        return target_path
    parent, suffix = target_path.parent, target_path.suffix
    counter = 1
    new_path = parent / f"{target_path.stem} ({counter}){suffix}"
    while new_path.exists():
        counter += 1
        new_path = parent / f"{target_path.stem} ({counter}){suffix}"
    return new_path
