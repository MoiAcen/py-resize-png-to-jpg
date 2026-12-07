"""階段二：互動式搬移工具

讀取排行榜快取（或現場關鍵字精算），讓使用者挑選要處理的標籤，
把達標的壓縮包搬到瘦身工作區，並可接續啟動轉檔腳本喵！
"""
import json
import os
import re
import shutil
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

from config import (
    SOURCE_DIR, TARGET_DIR, LOG_FILE, TARGETS_CACHE, HASH_CACHE_FILE,
    RESIZE_SCRIPT_NAME, MANUAL_TAG_FILE, TAG_RULE_FILE, MIN_ARCHIVE_SIZE_MB, ESTIMATED_REDUCTION_RATE,
    SHOW_TOP_N, RANK_PAGE_SIZE, RULE_TAG_SHOW_N, EXTRA_ANALYZE_DEFAULT,
    ESTIMATED_JPG_REDUCTION_RATE, JPEG_PROBLEM_RATIO, ARCHIVE_EXTENSIONS,
)
import archive_check
from common_utils import (
    clean_str, format_mb_or_gb, extract_all_tags, load_processed_files,
    save_clean_file, load_targets_cache, load_hash_cache, save_hash_cache,
    get_archive_image_stats, stats_png_ratio, stats_large_jpg_ratio,
    is_slim_target, get_safe_destination, load_lowgain_flags, flag_key,
    add_manual_tags, manual_tags_for, TEXT_IO,
    load_tag_rule, save_tag_rule, rule_tag_from_name,
)


def list_archives(src_path):
    """列出來源資料夾下所有支援的壓縮檔。"""
    return [
        f for f in src_path.rglob("*")
        if f.is_file() and f.suffix.lower() in ARCHIVE_EXTENSIONS
    ]


def clear_all_caches():
    """一鍵徹底清除所有舊快取檔（黑名單、Hash 快取、排行榜）。"""
    cleared = []
    for cache_path in (LOG_FILE, HASH_CACHE_FILE, TARGETS_CACHE):
        if os.path.exists(cache_path):
            try:
                os.remove(cache_path)
                cleared.append(cache_path.name)
            except Exception:
                pass

    if cleared:
        print(f"🧹 已成功徹底清除快取檔: {', '.join(cleared)}！下一次掃描將進行 100% 全新精算喵！")
    else:
        print("💡 目前沒有任何快取檔可清除喵！")


def files_matching_keyword(all_files, kw):
    """純檔名/標籤比對，列出關鍵字命中的壓縮包檔名。

    不開檔、不看內容，也不受黑名單與體積門檻影響——掛標籤是「怎麼歸類」，
    跟「這包值不值得瘦身」是兩回事。
    """
    kw_clean = kw.strip().lower()
    hits = []
    for f in all_files:
        tags = extract_all_tags(f.name)
        if any(kw_clean in t.lower() for t in tags) or kw_clean in f.name.lower():
            hits.append(f.name)
    return hits


def apply_keyword_tag(tag, hit_names):
    """把 tag 設成這些檔案的排序標籤（只寫對照表，不動檔名）。

    標籤名稱不一定等於搜尋關鍵字：[F] 搜尋後的 [T] 用關鍵字本身當名稱，
    [T] 直接加入標籤則可以另外取名。一個檔案只會有一個手動標籤，重新標記是取代。
    """
    tag = tag.strip()
    changed = add_manual_tags(hit_names, tag)
    if changed:
        print(f"\n🏷️ 已把標籤「{tag}」設到 {changed} 個檔案上"
              f"（記錄在 {MANUAL_TAG_FILE.name}，檔名一個字都沒改）")
        print(f"   這些包之後只會歸在 [{tag}] 這一個排序標籤底下（原本的手動標籤已被取代）；")
        print("   下次跑分析、或選 [E] 追加解析之後，排行榜就會反映出來喵！")
    else:
        print(f"\n💡 這 {len(hit_names)} 個檔案都已經是標籤「{tag}」了喵！")
    return changed


def add_tag_directly(src_path):
    """直接指定標籤名稱，再用檔名關鍵字挑出要套用的檔案。

    和 [F] 搜尋後的 [T] 不同：那邊標籤名稱就是搜尋關鍵字，而且得先搜到東西才有得選；
    這裡名稱可以自己取（例如 ABCDE），套用範圍另外用關鍵字決定（Enter 則用名稱本身）。
    """
    tag = input("\n👉 要加入的標籤名稱 (例如: ABCDE): ").strip()
    if not tag:
        print("⚠️ 未輸入標籤名稱喵！")
        return False

    kw_in = input(f"👉 套用到檔名含哪個關鍵字的檔案？(Enter 用「{tag}」本身): ").strip()
    kw = kw_in or tag

    hits = files_matching_keyword(list_archives(src_path), kw)
    if not hits:
        print(f"❌ 沒有任何檔名命中「{kw}」，沒有東西可以標記喵！")
        return False

    already = sum(1 for n in hits
                  if [t.lower() for t in manual_tags_for(n)] == [tag.lower()])
    print("-" * 75)
    print(f"🔎 檔名命中「{kw}」的壓縮包共 {len(hits)} 個，預覽前 5 個：")
    for name in hits[:5]:
        current = extract_all_tags(name)
        shown = '、'.join(current) if current else '無標籤'
        print(f"   • {clean_str(name)}   (目前標籤: {clean_str(shown)})")
    if len(hits) > 5:
        print(f"   … 另有 {len(hits) - 5} 個")
    if already:
        print(f"   ({already} 個已經是「{tag}」，不會重複標記)")
    print("-" * 75)

    answer = input(f"👉 要把這 {len(hits)} 個檔案都標成「{tag}」嗎？"
                   f"（目前的標籤會被取代）(y/N): ").strip().lower()
    if answer != 'y':
        print("💡 已取消，什麼都沒有改喵！")
        return False

    return bool(apply_keyword_tag(tag, hits))


def smart_analyze_keyword_on_the_fly(kw, src_path, processed_files, hash_cache):
    """現場針對關鍵字即時精算，回傳使用者選定要搬移的標籤清單。"""
    kw_clean = kw.strip().lower()
    lowgain_flags = load_lowgain_flags()

    print(f"\n🔍 正在全域對 [{SOURCE_DIR}] 進行即時檔頭精算（關鍵字: 「{kw}」）...")

    all_files = list_archives(src_path)
    keyword_hits = files_matching_keyword(all_files, kw)

    tag_stats = defaultdict(lambda: {
        'display_name': '',
        'sample_file': '',
        'qualified_count': 0,
        'archive_total_mb': 0.0,
        'est_png_disk_mb': 0.0,
        'est_jpg_disk_mb': 0.0,
        'est_saved_disk_mb': 0.0,
    })

    matched_files_count = 0

    for file_path in all_files:
        if (file_path.name.lower() in processed_files
                or file_path.name.lower() == LOG_FILE.name.lower()):
            continue

        if flag_key(file_path) in lowgain_flags:
            continue

        tags = extract_all_tags(file_path.name)
        matched_tags = [t for t in tags if kw_clean in t.lower()]

        # 標籤沒命中，但關鍵字出現在檔名裡，也視為命中
        if not matched_tags and kw_clean in file_path.name.lower():
            matched_tags = [kw.strip()]

        if not matched_tags:
            continue

        archive_mb = file_path.stat().st_size / (1024 * 1024)
        if archive_mb < MIN_ARCHIVE_SIZE_MB:
            continue

        stats_info, _ = get_archive_image_stats(file_path, hash_cache)
        is_success = stats_info['success']
        png_ratio = stats_png_ratio(stats_info)
        large_jpg_ratio = stats_large_jpg_ratio(stats_info)

        # 只有「PNG 與過大 JPG 都沒有」才列黑名單
        if is_success and png_ratio == 0 and stats_info['large_jpg_bytes'] == 0:
            save_clean_file(file_path.name)
            continue

        target = is_slim_target(stats_info)
        matched_files_count += 1

        for raw_tag in matched_tags:
            tag_key = raw_tag.lower()
            stats = tag_stats[tag_key]
            if not stats['display_name']:
                stats['display_name'] = raw_tag
            if not stats['sample_file']:
                stats['sample_file'] = file_path.name

            png_disk_mb = archive_mb * png_ratio
            jpg_disk_mb = archive_mb * large_jpg_ratio if large_jpg_ratio >= JPEG_PROBLEM_RATIO else 0.0
            saved_disk_mb = (png_disk_mb * ESTIMATED_REDUCTION_RATE
                             + jpg_disk_mb * ESTIMATED_JPG_REDUCTION_RATE)

            stats['archive_total_mb'] += archive_mb
            stats['est_png_disk_mb'] += png_disk_mb
            stats['est_jpg_disk_mb'] += jpg_disk_mb
            stats['est_saved_disk_mb'] += saved_disk_mb

            if target:
                stats['qualified_count'] += 1

    save_hash_cache(hash_cache)

    if not tag_stats:
        print(f"❌ 現場沒有找到任何包含關鍵字「{kw}」且符合瘦身條件的壓縮包喵！")
        if keyword_hits:
            # 沒有可瘦身的包，不代表不能整理歸類
            print(f"💡 不過有 {len(keyword_hits)} 個檔名命中這個關鍵字。")
            if input(f"👉 要把「{kw.strip()}」設成這些檔案的排序標籤嗎？(y/N): ").strip().lower() == 'y':
                apply_keyword_tag(kw, keyword_hits)
        return None

    results = sorted(tag_stats.values(), key=lambda x: x['est_saved_disk_mb'], reverse=True)

    print("-" * 75)
    print(f"📊 實時分析完畢！找到 {len(results)} 個相關標籤 (共 {matched_files_count} 個目標壓縮包)：")
    print("-" * 75)

    for idx, r in enumerate(results, start=1):
        safe_tag = clean_str(r['display_name'])
        total_mb_str = format_mb_or_gb(r['archive_total_mb'])
        png_mb_str = format_mb_or_gb(r['est_png_disk_mb'])
        jpg_mb_str = format_mb_or_gb(r['est_jpg_disk_mb'])
        save_mb_str = format_mb_or_gb(r['est_saved_disk_mb'])
        print(
            f" [{idx}] [{safe_tag}] ── 達標包: {r['qualified_count']} 個 | "
            f"PNG: {png_mb_str} | 過大JPG: {jpg_mb_str} | "
            f"預估可空出: ~{save_mb_str} (檔案總重 {total_mb_str})"
        )
        if r['sample_file']:
            print(f"        └─ 📄 {clean_str(r['sample_file'])}")

    print("-" * 75)
    print(" [A] 搬移上述分析到的【全部符合標籤】")
    print(" [1~N] 選擇上述單一標籤")
    if keyword_hits:
        print(f" [T] 把「{kw.strip()}」設成命中的 {len(keyword_hits)} 個檔案的排序標籤")
        print("     (只記在工具、不改檔名；這些檔案之後只會歸在這一個標籤底下)")
    print("-" * 75)

    sub_choice = input("👉 請選擇要執行的選項: ").strip().upper()
    if sub_choice == 'T' and keyword_hits:
        apply_keyword_tag(kw, keyword_hits)
        return None
    if sub_choice == 'A':
        return [r['display_name'] for r in results if r['qualified_count'] > 0]
    if sub_choice.isdigit():
        s_idx = int(sub_choice)
        if 1 <= s_idx <= len(results):
            return [results[s_idx - 1]['display_name']]

    return None


def remove_tags_from_targets_cache(moved_tags):
    """搬移完成後，只從排行榜快取移除已處理的標籤，其餘保留（全部清空才刪檔）。"""
    if not moved_tags or not os.path.exists(TARGETS_CACHE):
        return
    targets = load_targets_cache()
    if not targets:
        return

    moved_lower = {t.lower() for t in moved_tags}
    remaining = [t for t in targets if t.get('tag', '').lower() not in moved_lower]
    removed = len(targets) - len(remaining)
    if removed == 0:
        return

    try:
        if remaining:
            # 重新編號 rank，讓選單維持連續
            for new_rank, item in enumerate(remaining, start=1):
                item['rank'] = new_rank
            with open(TARGETS_CACHE, 'w', **TEXT_IO) as f:
                json.dump(remaining, f, ensure_ascii=False, indent=2)
        else:
            os.remove(TARGETS_CACHE)
        print(f"🧾 已從排行榜快取移除 {removed} 個已處理標籤，其餘 {len(remaining)} 個保留喵！")
    except Exception as e:
        print(f"⚠️ 更新排行榜快取失敗: {e}")


def move_files_for_pattern(src_path, dst_path, processed_files, hash_cache, search_regex,
                           target_kw=None, selected_tags=None):
    """依標籤正則（或全域）搬移達標的壓縮包到目標資料夾。"""
    all_files = list_archives(src_path)
    lowgain_flags = load_lowgain_flags()

    moved_count, skipped_count, total_moved_mb = 0, 0, 0

    for file_path in all_files:
        if (file_path.name.lower() == LOG_FILE.name.lower()
                or file_path.name.lower() in processed_files):
            skipped_count += 1
            continue

        # 試過但省太少的包：不再搬去 resize，免得來回空轉
        if flag_key(file_path) in lowgain_flags:
            skipped_count += 1
            continue

        archive_mb = file_path.stat().st_size / (1024 * 1024)
        if archive_mb < MIN_ARCHIVE_SIZE_MB:
            skipped_count += 1
            continue

        # 標籤比對（search_regex 為 None 代表全域搬移，不做標籤過濾）
        if search_regex:
            tags = extract_all_tags(file_path.name)
            matched = any(search_regex.search(f"[{t}]") for t in tags)
            if not matched and target_kw and target_kw.lower() in file_path.name.lower():
                matched = True
            if not matched:
                skipped_count += 1
                continue

        stats_info, _ = get_archive_image_stats(file_path, hash_cache)

        if is_slim_target(stats_info):
            safe_dst_path = get_safe_destination(dst_path / file_path.name)
            safe_name = clean_str(file_path.name)
            try:
                shutil.move(str(file_path), str(safe_dst_path))
                moved_count += 1
                total_moved_mb += archive_mb
                print(f"🚚 成功搬移: {safe_name} ({format_mb_or_gb(archive_mb)})")
            except Exception as e:
                print(f"❌ 搬移失敗 [{safe_name}]: {e}\n")
        else:
            skipped_count += 1

    save_hash_cache(hash_cache)

    print("\n" + "=" * 65)
    print(f"🎉 搬移完成！成功搬移 {moved_count} 個檔案 (已移交總體積: {format_mb_or_gb(total_moved_mb)}) 喵！")
    print("=" * 65)

    if moved_count > 0:
        remove_tags_from_targets_cache(selected_tags)
        trigger_resize_prompt()


def resize_script_path():
    """resize.py 的位置：以本檔所在的資料夾為準，不依賴執行時所在的工作目錄。"""
    return Path(__file__).resolve().parent / RESIZE_SCRIPT_NAME


def run_resize_script(extra_args=()):
    """在子行程啟動 resize.py，回傳是否正常結束。extra_args 例如 ('--recheck',)。"""
    script = resize_script_path()
    if not script.exists():
        print(f"💡 提醒：找不到瘦身腳本 [{script}] 喵！")
        return False

    label = ' '.join(extra_args)
    print(f"\n🚀 正在啟動 {script.name} {label}...\n" + "=" * 65 + "\n")
    try:
        result = subprocess.run([sys.executable, str(script), *extra_args],
                                cwd=str(script.parent))
    except Exception as e:
        print(f"❌ 執行瘦身腳本失敗: {e} 喵！")
        return False
    if result.returncode != 0:
        print(f"⚠️ {script.name} 結束時回傳代碼 {result.returncode} 喵！")
        return False
    return True


def trigger_resize_prompt():
    """搬移完成後，詢問是否接著啟動轉檔腳本。"""
    print("\n" + "=" * 65)
    if not resize_script_path().exists():
        print(f"💡 提醒：找不到瘦身腳本 [{resize_script_path()}] 喵！")
        print("=" * 65)
        return

    user_input = input(
        f"❓ 搬移已完成！是否要立即啟動瘦身腳本 [{RESIZE_SCRIPT_NAME}] 進行轉檔？(y/N): "
    ).strip().lower()
    if user_input == 'y':
        run_resize_script()
    else:
        print("💡 已跳過自動瘦身，後續可自行手動執行 resize.py 喵！")
    print("=" * 65)


def count_waiting_archives():
    """工作區裡等著被 resize 處理的壓縮包數（判斷方式與 resize.py 一致）。"""
    workspace = Path(TARGET_DIR)
    if not workspace.exists():
        return 0
    return sum(
        1 for f in workspace.glob('*')
        if f.is_file() and f.suffix.lower() in ARCHIVE_EXTENSIONS
        and not f.name.endswith('_temp_processing.zip')
    )


def run_resize_menu():
    """直接執行 resize.py，不必先搬移。也能在這裡查看或重評「效率不足」標記。"""
    waiting = count_waiting_archives()
    flagged = len(load_lowgain_flags())

    print("-" * 75)
    print(f"🛠️ 直接執行 resize.py：處理 [{TARGET_DIR}] 裡現有的壓縮包")
    print(f"   工作區目前有 {waiting} 個壓縮包待處理；{flagged} 個已標記為「效率不足」")
    print("-" * 75)
    print(" [Enter] 直接處理工作區裡的壓縮包")
    print(" [L] 先列出「效率不足」標記（只查看，不處理任何東西）")
    print(" [R] 忽略標記，全部重新評估後再處理 (--recheck)")
    print(" [Q] 取消")
    print("-" * 75)

    choice = input("👉 請選擇: ").strip().upper()
    if choice == 'Q':
        print("💡 已取消喵！")
        return False
    if choice == 'L':
        return run_resize_script(('--list-flags',))
    if choice not in ('', 'R'):
        print("❌ 輸入無效喵！")
        return False

    if waiting == 0:
        # 空跑沒有意義，也省得使用者以為它在忙
        print(f"💡 工作區 [{TARGET_DIR}] 目前沒有壓縮包。先用排行榜、[F]、[0] 等選項把檔案搬進來再處理喵！")
        return False

    return run_resize_script(('--recheck',) if choice == 'R' else ())


def run_archive_check_menu(src_path):
    """檢查來源收藏庫裡所有壓縮包的完整性，壞的搬到失敗區（FAILED_DIR）。"""
    from config import FAILED_DIR
    total = len(archive_check.find_archives(src_path, FAILED_DIR))

    print("-" * 75)
    print(f"🔎 檢查壓縮包完整性：[{clean_str(str(src_path))}] 底下共 {total} 個壓縮包")
    print(f"   有問題的會搬到失敗區 [{FAILED_DIR}]，旁邊附同名 .txt 說明原因")
    saved = archive_check.load_checkpoint()
    if saved and saved.get('entries'):
        print(f"   📌 有上次的檢查進度（已記錄 {len(saved['entries'])} 個結果）：開始檢查時會問你要不要從那裡繼續")
    print("-" * 75)
    print(" [Enter] 完整檢查（讀完每個檔案校驗 CRC，最準；收藏庫大會花很久）")
    print(" [K] 快速檢查（只看壓縮包結構，抓得到截斷與檔頭損毀，抓不到內容壞掉）")
    print(" [P] 只預覽（完整檢查，但不搬任何檔案）")
    print(" [Q] 取消")
    print("-" * 75)

    choice = input("👉 請選擇: ").strip().upper()
    if choice == 'Q':
        print("💡 已取消喵！")
        return None
    if choice not in ('', 'K', 'P'):
        print("❌ 輸入無效喵！")
        return None
    if total == 0:
        print("💡 沒有壓縮包可檢查喵！")
        return None

    def confirm(n):
        answer = input(f"❓ 要把這 {n} 個有問題的壓縮包搬到失敗區嗎？(Y/n): ").strip().lower()
        return answer != 'n'

    def resume(info):
        return archive_check.ask_resume(info, input)

    return archive_check.check_library(src_path, deep=(choice != 'K'), confirm=confirm,
                                       dry_run=(choice == 'P'), resume=resume)


def show_full_ranking(targets):
    """分頁翻閱完整排行榜（資料來自 analysis 寫進快取的前 SAVE_RANK_N 名）。"""
    if not targets:
        print("💡 目前沒有排行榜快取，先跑一次 analysis.py 或選 [E] 追加解析喵！")
        return

    total = len(targets)
    page_size = max(1, RANK_PAGE_SIZE)
    pages = (total + page_size - 1) // page_size
    page = 0

    while True:
        start = page * page_size
        chunk = targets[start:start + page_size]

        print("\n" + "=" * 75)
        print(f"🏆 【完整排行榜】第 {page + 1}/{pages} 頁 (第 {start + 1}~{start + len(chunk)} 名，共 {total} 名)")
        print("=" * 75)
        for t in chunk:
            tag_name = clean_str(t['tag'])
            print(f" [{t['rank']:>3}] [{tag_name}] ── PNG: {format_mb_or_gb(t['png_mb'])} | "
                  f"過大JPG: {format_mb_or_gb(t.get('jpg_mb', 0))} | "
                  f"預估可省 ~{format_mb_or_gb(t['est_saved_mb'])} "
                  f"({t['total_files']} 個檔案)")
            if t.get('sample'):
                print(f"          └─ 📄 {clean_str(t['sample'])}")
        print("=" * 75)

        nav = []
        if page + 1 < pages:
            nav.append("[Enter] 下一頁")
        if page > 0:
            nav.append("[P] 上一頁")
        nav.append("[數字] 跳到第 N 頁")
        nav.append("[Q] 回選單")
        choice = input("👉 " + " | ".join(nav) + ": ").strip().upper()

        if choice == 'Q':
            return
        if choice == 'P':
            page = max(0, page - 1)
            continue
        if choice.isdigit():
            want = int(choice)
            if 1 <= want <= pages:
                page = want - 1
            else:
                print(f"⚠️ 只有 {pages} 頁喵！")
            continue
        if page + 1 >= pages:      # 已經是最後一頁，Enter 就離開
            return
        page += 1


def run_extra_analysis():
    """追加解析：補掃指定筆數還沒解析過的壓縮包，然後重新排名。"""
    raw = input(f"\n👉 要追加解析幾筆？(直接 Enter 用 {EXTRA_ANALYZE_DEFAULT}): ").strip()
    if raw:
        if not raw.isdigit() or int(raw) <= 0:
            print("⚠️ 請輸入正整數喵！")
            return False
        count = int(raw)
    else:
        count = EXTRA_ANALYZE_DEFAULT

    # 延後匯入：analysis 是用 subprocess 啟動本腳本，不會反過來 import，沒有循環問題
    import analysis

    print(f"\n🔍 開始追加解析 {count} 筆...\n" + "=" * 75)
    try:
        # auto_next=False：從搬移工具裡呼叫，跑完不要再把搬移工具開一次
        analysis.main(scan_limit=count, auto_next=False)
    except Exception as e:
        print(f"❌ 追加解析失敗: {e} 喵！")
        return False
    print("=" * 75)
    return True


def rule_tag_wizard(src_path):
    """無標籤檔案：用「分隔符 + 第幾段」切出標籤，看過再決定要不要採用。

    採用的標籤會記進規則檔，之後新進來的無標籤檔案只要切出相同結果就自動歸位；
    沒採用的（日期、流水號那種）維持無標籤，不會汙染排行榜。
    """
    rule = load_tag_rule()

    sep_in = input(f"\n👉 用什麼分隔符切檔名？(Enter 用「{rule['separator']}」): ").strip()
    separator = sep_in or rule['separator']

    field_in = input(f"👉 取第幾段？(Enter 用第 {rule['field']} 段): ").strip()
    if field_in:
        if not field_in.isdigit() or int(field_in) < 1:
            print("⚠️ 請輸入 1 以上的整數喵！")
            return False
        field = int(field_in)
    else:
        field = rule['field']

    print(f"\n🔍 正在找無標籤的壓縮包，並用「{separator}」切第 {field} 段...")

    groups = defaultdict(lambda: {'display': '', 'files': [], 'mb': 0.0})
    untagged_total = 0
    for file_path in list_archives(src_path):
        if extract_all_tags(file_path.name):      # 已經有標籤（含規則已採用的）就不動它
            continue
        untagged_total += 1
        tag = rule_tag_from_name(file_path.name, separator, field)
        if not tag:
            continue
        g = groups[tag.lower()]
        if not g['display']:
            g['display'] = tag
        g['files'].append(file_path.name)
        g['mb'] += file_path.stat().st_size / (1024 * 1024)

    if not groups:
        print(f"💡 {untagged_total} 個無標籤的包裡，沒有一個切得出東西"
              f"（檔名裡要有「{separator}」才算）喵！")
        return False

    results = sorted(groups.values(), key=lambda g: g['mb'], reverse=True)
    cut_out = sum(len(g['files']) for g in results)

    # 切出來的組別可能上百組，全列出來反而看不到重點，只看體積最大的前幾組
    shown = results[:RULE_TAG_SHOW_N] if RULE_TAG_SHOW_N else results
    rest = len(results) - len(shown)

    print("-" * 75)
    print(f"📊 無標籤的包共 {untagged_total} 個，其中 {cut_out} 個切得出標籤，"
          f"分成 {len(results)} 組（臨時排序，還沒生效）：")
    if rest:
        print(f"   以下只列體積最大的前 {len(shown)} 組，其餘 {rest} 組這次不列")
    print("-" * 75)
    for idx, g in enumerate(shown, start=1):
        print(f" [{idx}] [{clean_str(g['display'])}] ── {len(g['files'])} 個檔案 | "
              f"合計 {format_mb_or_gb(g['mb'])}")
        print(f"        └─ 📄 {clean_str(g['files'][0])}")
    print("-" * 75)
    print(f" [A] 採用上列 {len(shown)} 組")
    print(" [1,3,5] 採用指定編號（逗號分隔）")
    print(" [Q] 取消，什麼都不改")
    if rest:
        print(f" 💡 採用之後再進來一次，沒列到的 {rest} 組就會遞補上來")
    print("-" * 75)

    choice = input("👉 要採用哪些？: ").strip().upper()
    if not choice or choice == 'Q':
        print("💡 已取消，規則與標籤都沒有變動喵！")
        return False

    if choice == 'A':
        chosen = shown
    else:
        chosen = []
        for part in choice.split(','):
            part = part.strip()
            if not part.isdigit() or not (1 <= int(part) <= len(shown)):
                print(f"⚠️ 無效的編號「{part}」，這次先不動喵！")
                return False
            chosen.append(shown[int(part) - 1])

    accepted = list(rule.get('accepted') or [])
    accepted_lower = {a.lower() for a in accepted}
    added_tags, added_files = 0, 0
    for g in chosen:
        if g['display'].lower() in accepted_lower:
            continue
        accepted.append(g['display'])
        accepted_lower.add(g['display'].lower())
        added_tags += 1
        added_files += len(g['files'])

    if not added_tags:
        print("💡 這些標籤先前都已經採用過了喵！")
        return False

    if not save_tag_rule({'separator': separator, 'field': field, 'accepted': accepted}):
        return False

    print(f"\n🏷️ 已採用 {added_tags} 個標籤，涵蓋 {added_files} 個檔案"
          f"（規則記在 {TAG_RULE_FILE.name}，檔名一個字都沒改）")
    print(f"   規則：用「{separator}」切，取第 {field} 段")
    print("   下次跑分析、或選 [E] 追加解析之後，排行榜就會反映出來；")
    print("   之後新進來的無標籤檔案只要切出相同標籤，也會自動歸到同一組喵！")
    return True


def print_menu(targets):
    """印出主選單（含排行榜快取內容，若有）。

    快取裡可能存了幾百名，但選單只列前 SHOW_TOP_N 名，免得洗版；
    要看完整名次用 [R] 顯示全排名翻頁。
    """
    shown = targets[:SHOW_TOP_N]
    if targets:
        print(f"📋 【從 analysis.py 載入的排行榜選單】(共 {len(targets)} 名，以下列出前 {len(shown)} 名)：")
        print("-" * 75)
        for t in shown:
            tag_name = clean_str(t['tag'])
            png_str = format_mb_or_gb(t['png_mb'])
            jpg_str = format_mb_or_gb(t.get('jpg_mb', 0))
            save_str = format_mb_or_gb(t['est_saved_mb'])
            print(f" [{t['rank']}] [{tag_name}] ── PNG: {png_str} | 過大JPG: {jpg_str} | 預估可省 ~{save_str}")
            if t.get('sample'):
                print(f"        └─ 📄 {clean_str(t['sample'])}")
    else:
        print("💡 提醒：目前無排行榜快取 (不影響搜尋，可直接輸入 [F] 進行即時精算) 喵！")

    print("-" * 75)
    if targets:
        print(f" [A] 搬移上述 Top {len(shown)} 排行榜【全部標籤】")
        print(f" [R] 顯示全排名 (分頁翻閱全部 {len(targets)} 名)")
        print(f" [數字] 搬移指定名次的單一標籤 (可直接輸入全排名的名次，1~{len(targets)})")
    print(" [F] 關鍵字搜尋 (發動即時精算/Hash快取)")
    print(" [0] 全部檔案套用Resize")
    print(" [M] 手動輸入標籤進行精準比對")
    print(" [E] 追加解析 (指定筆數，補掃還沒解析過的壓縮包後重新排名)")
    print(" [S] 無標籤檔案快速分類 (用分隔符切檔名，看過再決定採用哪些標籤)")
    print(" [T] 直接加入標籤 (自己取標籤名稱，再用檔名關鍵字指定要套用的檔案)")
    print(" [X] 直接執行 Resize (處理工作區現有的壓縮包；也能在這裡查看/重評「效率不足」標記)")
    print(" [V] 檢查所有壓縮包完整性 (有問題的搬到失敗區)")
    print(" [C] 徹底清除所有舊快取檔 (包含黑名單與舊 Hash 快取)")
    print(" [Q] 離開")
    print("-" * 75)


def resolve_selection(user_choice, targets, src_path, processed_files, hash_cache):
    """把使用者選項解析成 (selected_tags, target_kw)；回傳 None 代表本輪不執行搬移。"""
    if user_choice == 'A':
        if not targets:
            print("⚠️ 目前沒有排行榜快取，請改用 [F] 關鍵字搜尋喵！")
            return None
        selected_tags = [t['tag'] for t in targets[:SHOW_TOP_N]]
        print(f"\n🚀 已選擇搬移 Top {len(selected_tags)} 全榜標籤喵！")
        return selected_tags, None

    if user_choice == 'F':
        kw = input("\n👉 請輸入要搜尋精算的標籤關鍵字 (例如: Kurohime): ").strip()
        if not kw:
            print("⚠️ 未輸入關鍵字喵！")
            return None
        res_tags = smart_analyze_keyword_on_the_fly(kw, src_path, processed_files, hash_cache)
        if not res_tags:
            return None
        print(f"\n🚀 已精準鎖定選擇 {len(res_tags)} 個標籤進行搬移喵！")
        return res_tags, kw

    if user_choice == '0':
        print("\n🚀 已選擇【全部檔案套用Resize】，所有符合條件的壓縮包都會搬去處理喵！")
        return [], None

    if user_choice == 'M':
        raw_in = input("👉 請輸入要比對的標籤文字: ").strip()
        if not raw_in:
            print("⚠️ 未輸入標籤喵！")
            return None
        return [raw_in], None

    if user_choice.isdigit():
        if not targets:
            print("❌ 當前無排行榜選單，請選擇 [F] 輸入關鍵字進行搜尋喵！")
            return None
        idx = int(user_choice)
        if not (1 <= idx <= len(targets)):
            print("❌ 無效的數字選項喵！")
            return None
        selected_tags = [targets[idx - 1]['tag']]
        print(f"\n🚀 已選擇標籤: [{selected_tags[0]}] 喵！")
        return selected_tags, None

    print("❌ 輸入無效喵！")
    return None


def main():
    src_path = Path(SOURCE_DIR).resolve()
    dst_path = Path(TARGET_DIR).resolve()

    if not src_path.exists():
        print(f"❌ 錯誤：來源目錄 [{SOURCE_DIR}] 不存在喵！")
        return

    dst_path.mkdir(parents=True, exist_ok=True)
    processed_files = load_processed_files()
    hash_cache = load_hash_cache()

    print("========================================")
    print("🐱 互動式搬移工具 - 檔名 Hash 快取雙引擎版 (moveToResize.py) 喵！")
    print("========================================\n")

    # 主選單迴圈：每次動作結束後回到選單，直到選 [Q] 離開
    while True:
        targets = load_targets_cache()   # 每輪重讀，反映搬移後已移除的標籤
        print_menu(targets)

        user_choice = input("👉 請選擇要執行的選項: ").strip().upper()

        if user_choice == 'Q':
            print("👋 掰掰喵！(ฅ'ω'ฅ)")
            break

        if user_choice == 'C':
            clear_all_caches()
            print()
            continue

        if user_choice == 'S':
            rule_tag_wizard(src_path)
            print()
            continue

        if user_choice == 'T':
            add_tag_directly(src_path)
            print()
            continue

        if user_choice == 'X':
            run_resize_menu()
            print()
            continue

        if user_choice == 'V':
            run_archive_check_menu(src_path)
            print()
            continue

        if user_choice == 'R':
            show_full_ranking(targets)
            print()
            continue

        if user_choice == 'E':
            if run_extra_analysis():
                # analysis 剛把快取寫新了，重讀才拿得到剛解析出來的資料
                hash_cache = load_hash_cache()
                processed_files = load_processed_files()
            print()
            continue

        selection = resolve_selection(user_choice, targets, src_path, processed_files, hash_cache)
        if selection is None:
            print()
            continue

        selected_tags, target_kw = selection

        if selected_tags:
            escaped_patterns = [
                r'[\(【\[\（]\s*' + re.escape(t) + r'\s*[\)】\]\）]'
                for t in selected_tags
            ]
            search_regex = re.compile(f"({'|'.join(escaped_patterns)})", re.IGNORECASE)
        else:
            search_regex = None

        move_files_for_pattern(src_path, dst_path, processed_files, hash_cache,
                               search_regex, target_kw, selected_tags)
        print()   # 回到選單前空一行


if __name__ == '__main__':
    main()
