"""文件夹监听 CSV 自动导入

轮询监听一个文件夹，发现新的「区域汇总 CSV」（监控点在线状态统计导出）后
自动导入为巡检记录。导入语义与批量导入页（templates/bulk_import.html）的
「区域汇总 CSV」分支保持一致：

- 匹配/自动创建巡检对象（区域名 → 对象名）
- 按对象所属仪表盘类型的 labels 拼装 status_detail（未配置类型时用默认指标集）
- 结果判定优先走对象的指标阈值配置（_check_metrics_thresholds），
  无阈值时回退前端同款默认规则：在线率 <90 异常、<100 需关注、否则正常

设计约束：
- 仅用标准库轮询（不引 watchdog 依赖），兼容 Windows 网络共享目录
- 导入成功的文件移入 processed/ 子目录，无法解析的移入 failed/，
  避免同一文件被反复导入
- 已处理文件按 (文件名, 大小, mtime) 记入状态文件，服务重启后也不会重复导入
- 监控导出软件可能在文件未写完时被扫描到，故要求连续两次扫描大小/mtime
  稳定后才导入
"""

import csv
import io
import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from config import data_file, data_subdir
from models.inspection import InspectionObject, InspectionRecord, SessionLocal

logger = logging.getLogger('csv_watch')

CONFIG_PATH = data_file('csv_watch.json')
STATE_PATH = data_file('csv_watch_state.json')
PENDING_PATH = data_file('csv_watch_pending.json')

# 状态文件最多保留的已处理文件记录数
MAX_PROCESSED_RECORDS = 200
# 内存中保留的最近事件条数（页面展示用）
MAX_EVENTS = 50
# 文件大小/mtime 稳定所需的最少扫描次数
STABLE_CHECKS = 2
# 待确认创建队列最多保留的区域项数（超出丢弃最旧）
MAX_PENDING_ITEMS = 200

DEFAULT_CONFIG = {
    'enabled': False,
    'watch_dir': '',
    'interval': 15,               # 扫描间隔（秒）
    'file_pattern': '*.csv',      # 只处理匹配的文件（支持通配符）
    'auto_create_objects': True,  # 区域无匹配对象时自动创建
    'confirm_create_objects': False,  # 自动创建前需人工确认（无匹配区域挂入待确认队列）
    'object_name': '',            # 自动创建对象时的系统名称（留空则默认使用区域名称）
    'device_type': '监控',         # 自动创建对象时的类型
    'move_processed': True,       # 导入后把文件移入 processed/ 子目录
}

# 无仪表盘类型配置时使用的默认指标（顺序即 status_detail 拼装顺序）
DEFAULT_LABELS = ['监控点总数', '在线数', '离线数', '未检测数', '白名单数', '在线率']

_lock = threading.Lock()
_thread_started = False
_events = []          # 最近事件（内存环形缓冲）
_stable_files = {}    # path -> (size, mtime, 连续稳定次数)


def _load_json(path, default):
    try:
        if Path(path).exists():
            with open(path, 'r', encoding='utf-8') as f:
                return json.load(f)
    except (OSError, ValueError) as e:
        logger.warning(f'读取 {path} 失败: {e}')
    return default


def _save_json(path, data):
    try:
        tmp = f'{path}.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError as e:
        logger.warning(f'写入 {path} 失败: {e}')


def load_config():
    """读取配置，环境变量仅在配置文件不存在时作为初始值"""
    cfg = dict(DEFAULT_CONFIG)
    stored = _load_json(CONFIG_PATH, {})
    if isinstance(stored, dict):
        cfg.update({k: v for k, v in stored.items() if k in DEFAULT_CONFIG})
    else:
        # 首次运行：允许 .env 提供初始值
        env_dir = os.environ.get('CSV_WATCH_DIR', '').strip()
        if env_dir:
            cfg['watch_dir'] = env_dir
            cfg['enabled'] = os.environ.get('CSV_WATCH_ENABLED', '').strip().lower() in ('1', 'true', 'yes')
        try:
            cfg['interval'] = max(5, int(os.environ.get('CSV_WATCH_INTERVAL', cfg['interval'])))
        except ValueError:
            pass
    return cfg


def save_config(cfg):
    clean = {k: cfg.get(k, DEFAULT_CONFIG[k]) for k in DEFAULT_CONFIG}
    try:
        clean['interval'] = max(5, int(clean['interval']))
    except (TypeError, ValueError):
        clean['interval'] = DEFAULT_CONFIG['interval']
    clean['enabled'] = bool(clean['enabled'])
    clean['watch_dir'] = str(clean['watch_dir'] or '').strip()
    clean['auto_create_objects'] = bool(clean['auto_create_objects'])
    clean['confirm_create_objects'] = bool(clean['confirm_create_objects'])
    clean['object_name'] = str(clean.get('object_name') or '').strip()
    clean['device_type'] = str(clean.get('device_type') or DEFAULT_CONFIG['device_type']).strip()
    clean['move_processed'] = bool(clean['move_processed'])
    _save_json(CONFIG_PATH, clean)
    return clean


def _add_event(kind, message, detail=None):
    """记录一条最近事件（线程安全，仅保留最近 MAX_EVENTS 条）"""
    with _lock:
        _events.append({
            'at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'kind': kind,
            'message': message,
            'detail': detail or '',
        })
        del _events[:-MAX_EVENTS]
    logger.info(f'[{kind}] {message}')


# ---------------------------------------------------------------- CSV 解析

def _unwrap_cell(value):
    """剥离监控软件导出的 Excel 引用包装：="值" -> 值"""
    s = (value or '').strip()
    if s.startswith('="') and s.endswith('"') and len(s) >= 3:
        s = s[2:-1]
    return s.strip()


def _read_csv_rows(path):
    """读取 CSV，兼容 UTF-8(-BOM)/GBK/GB18030/UTF-16 编码，返回二维列表"""
    raw = Path(path).read_bytes()
    if not raw:
        return []
    encoding_candidates = []
    if raw[:2] in (b'\xff\xfe', b'\xfe\xff'):
        encoding_candidates.append('utf-16')
    encoding_candidates += ['utf-8-sig', 'gbk', 'gb18030']
    text = None
    for enc in encoding_candidates:
        try:
            text = raw.decode(enc)
            break
        except (UnicodeDecodeError, LookupError):
            continue
    if text is None:
        text = raw.decode('utf-8', errors='replace')

    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=',;\t')
    except csv.Error:
        dialect = csv.excel
    rows = [row for row in csv.reader(io.StringIO(text), dialect)]
    # 去掉整行为空/全 None 的行（含导出文件末尾的空行、行尾多余逗号产生的空尾列）
    cleaned = []
    for row in rows:
        cells = [_unwrap_cell(c) for c in row]
        while cells and cells[-1] == '':
            cells.pop()
        if any(c for c in cells):
            cleaned.append(cells)
    return cleaned


def _find_col(headers, aliases):
    for alias in aliases:
        for i, h in enumerate(headers):
            if alias in h:
                return i
    return -1


def _parse_num(v):
    digits = ''.join(ch for ch in str(v or '') if ch.isdigit() or ch == '-')
    try:
        return int(digits) if digits else 0
    except ValueError:
        return 0


def _parse_rate(v):
    s = str(v or '').replace('%', '').replace(',', '').strip()
    try:
        return float(s) if s else None
    except ValueError:
        return None


def parse_aggregated_rows(rows):
    """解析「区域汇总 CSV」为中间数据列表，表头不匹配时返回 None"""
    if not rows:
        return None
    headers = rows[0]
    header_text = ' '.join(headers)
    if '在线率' not in header_text or ('总数' not in header_text and '在线数' not in header_text):
        return None
    c_area = _find_col(headers, ['所在区域', '区域', '位置'])
    c_total = _find_col(headers, ['监控点总数', '总数', '设备总数'])
    c_online = _find_col(headers, ['在线数', '在线'])
    c_offline = _find_col(headers, ['离线数', '离线'])
    c_undetect = _find_col(headers, ['未检测数', '未检测'])
    c_white = _find_col(headers, ['白名单数', '白名单'])
    c_rate = _find_col(headers, ['在线率'])
    if c_area < 0 or c_total < 0:
        return None

    parsed = []
    for row in rows[1:]:
        area = row[c_area] if c_area < len(row) else ''
        if not area:
            continue
        total = _parse_num(row[c_total]) if c_total < len(row) else 0
        online = _parse_num(row[c_online]) if c_online >= 0 and c_online < len(row) else 0
        offline = _parse_num(row[c_offline]) if c_offline >= 0 and c_offline < len(row) else 0
        undetected = _parse_num(row[c_undetect]) if c_undetect >= 0 and c_undetect < len(row) else 0
        whitelist = _parse_num(row[c_white]) if c_white >= 0 and c_white < len(row) else 0
        rate = _parse_rate(row[c_rate]) if c_rate >= 0 and c_rate < len(row) else None
        if rate is None:
            rate = round(online / total * 100, 2) if total > 0 else 0.0
        parsed.append({
            'area': area, 'total': total, 'online': online, 'offline': offline,
            'undetected': undetected, 'whitelist': whitelist, 'rate': rate,
        })
    return parsed


# ---------------------------------------------------------------- 导入

def _object_labels(obj):
    """对象所属仪表盘类型的 labels（显示名列表），无则用默认指标集"""
    from app_routes import _load_dashboard_types
    for dt in _load_dashboard_types():
        if dt.get('category') == obj.device_type:
            labels = dt.get('labels') or {}
            if labels:
                return list(labels.keys())
    return DEFAULT_LABELS


def _build_status_detail(d, labels):
    """按 labels 拼装 status_detail，与批量导入前端 buildStatusDetail 一致"""
    label_map = {
        '监控点总数': d['total'], '总数': d['total'], '设备总数': d['total'],
        '在线': d['online'], '在线数': d['online'],
        '离线': d['offline'], '离线数': d['offline'],
        '未检测': d['undetected'], '未检测数': d['undetected'],
        '白名单': d['whitelist'], '白名单数': d['whitelist'],
        '在线率': f"{d['rate']:.2f}%",
    }
    parts = []
    for k in labels:
        if k in label_map:
            parts.append(f'{k}: {label_map[k]}')
    # 未检测/白名单为 0 时省略（与前端一致）
    return '; '.join(p for p in parts
                     if not p.startswith('未检测: 0') and not p.startswith('白名单: 0'))


def _area_candidates(name, aliases=None):
    """区域名的候选匹配串：别名归一后全名 + 原名 + 层级路径末段（小写去重）。
    Pass 1 与 _match_object 共用，保证两个匹配器对候选的口径一致。
    """
    aliases = aliases or {}
    cands = []
    for a in [aliases.get(name, name), name]:
        ac = (a or '').strip().lower()
        if ac and ac not in cands:
            cands.append(ac)
        for sep in ['/', '\\']:
            if sep in (a or ''):
                parts = [p.strip().lower() for p in a.split(sep) if p.strip()]
                if parts and parts[-1] not in cands:
                    cands.append(parts[-1])
    return cands


def _match_object_exact(name, all_objects, aliases=None):
    """只按 精确位置 -> 精确名称 匹配（不含模糊）：同一区域多行可共享同一对象"""
    if not name:
        return None
    candidates = _area_candidates(name, aliases)
    for cand in candidates:
        for obj in all_objects:
            if (obj.location or '').strip().lower() == cand:
                return obj
    for cand in candidates:
        for obj in all_objects:
            if (obj.name or '').strip().lower() == cand:
                return obj
    return None


def _match_object(name, all_objects, reserved_ids=frozenset(), aliases=None):
    """区域名匹配巡检对象：
    支持位置匹配、名称匹配、位置别名以及层级路径拆分。
    按 精确位置 -> 精确名称 -> 包含位置 -> 包含名称 顺序判定。
    reserved_ids 中的对象不参与匹配（防止其他行精确命中的对象被模糊匹配抢占）。
    """
    if not name:
        return None
    candidates = _area_candidates(name, aliases)

    # 1. 精确匹配 location
    for cand in candidates:
        for obj in all_objects:
            if obj.id in reserved_ids:
                continue
            if (obj.location or '').strip().lower() == cand:
                return obj

    # 2. 精确匹配 name
    for cand in candidates:
        for obj in all_objects:
            if obj.id in reserved_ids:
                continue
            if (obj.name or '').strip().lower() == cand:
                return obj

    # 3. 包含匹配 location
    for cand in candidates:
        for obj in all_objects:
            if obj.id in reserved_ids:
                continue
            obj_loc = (obj.location or '').strip().lower()
            if obj_loc and (obj_loc in cand or cand in obj_loc):
                return obj

    # 4. 包含匹配 name
    for cand in candidates:
        for obj in all_objects:
            if obj.id in reserved_ids:
                continue
            obj_name = (obj.name or '').strip().lower()
            if obj_name and (obj_name in cand or cand in obj_name):
                return obj

    return None


def _rate_result(rate):
    """无阈值配置时的默认结果规则（与批量导入前端一致）"""
    if rate < 90:
        return '异常'
    if rate < 100:
        return '需关注'
    return '正常'


def _existing_metrics_keys(session, obj_id, day):
    """对象在指定日期已有记录的 metrics 集合，用于避免重复导入同一份统计"""
    day_start = datetime(day.year, day.month, day.day)
    day_end = datetime(day.year, day.month, day.day, 23, 59, 59)
    keys = set()
    records = session.query(InspectionRecord).filter(
        InspectionRecord.object_id == obj_id,
        InspectionRecord.timestamp >= day_start,
        InspectionRecord.timestamp <= day_end,
    ).all()
    for r in records:
        if r.metrics:
            keys.add(r.metrics)
    return keys


def import_aggregated_rows(parsed, source_name, file_timestamp, cfg):
    """把解析后的区域统计数据写入巡检记录，返回统计信息"""
    from app_routes import (
        _check_metrics_thresholds,
        _load_dashboard_types,
        _load_global_vars,
        _sync_virtual_metrics_for_dtype,
    )

    imported = created = skipped_dup = queued = 0
    session = SessionLocal()
    try:
        all_objects = session.query(InspectionObject).filter_by(status='active').all()
        global_vars = _load_global_vars()
        aliases = global_vars.get('location_aliases', {})

        # 双阶段匹配，防短名抢占：
        # Pass 1 精确匹配不互斥 —— 同一区域的重复行/别名行归并到同一对象；
        # Pass 2 模糊匹配只允许落到未被精确命中的对象上，防止短名抢占。
        matched_map = {}     # row_index -> obj
        exact_claimed = set()

        # Pass 1: 精确匹配（location / name）
        for idx, d in enumerate(parsed):
            area = d.get('area', '')
            if not area:
                continue
            obj = _match_object_exact(area, all_objects, aliases=aliases)
            if obj:
                matched_map[idx] = obj
                exact_claimed.add(obj.id)

        # Pass 2: 对尚未匹配的行尝试包含匹配
        for idx, d in enumerate(parsed):
            if idx in matched_map:
                continue
            area = d.get('area', '')
            if not area:
                continue
            obj = _match_object(area, all_objects, reserved_ids=exact_claimed, aliases=aliases)
            if obj:
                matched_map[idx] = obj

        synced_dtypes = set()
        pending_groups = {}   # 确认模式下挂起的无匹配区域
        for idx, d in enumerate(parsed):
            area = d.get('area', '')
            if not area:
                continue
            obj = matched_map.get(idx)
            if not obj:
                # 同一区域在本次导入中已自动创建过时归并到该对象，避免建出重复对象
                obj = _match_object_exact(area, all_objects, aliases=aliases)
            if not obj:
                if not cfg.get('auto_create_objects', True):
                    _add_event('skip', f"区域「{area}」无匹配对象，跳过（未开启自动创建）")
                    continue
                if cfg.get('confirm_create_objects'):
                    # 确认模式：不直接建对象，挂入待确认队列（匹配行不受影响）
                    key = (aliases.get(area, area) or area).strip().lower()
                    g = pending_groups.setdefault(key, {'area': area, 'rows': []})
                    g['rows'].append({'data': d, 'ts': file_timestamp.isoformat(), 'source': source_name})
                    continue
                # 用户自定义系统名称配置，未配置时回退为区域名称
                custom_name = (cfg.get('object_name') or '').strip()
                obj_name = custom_name if custom_name else area
                obj = InspectionObject(
                    name=obj_name,
                    location=area,
                    device_type=cfg.get('device_type') or DEFAULT_CONFIG['device_type'],
                    description=f'CSV监听自动创建 [{source_name}]',
                    status='active',
                )
                session.add(obj)
                session.flush()
                all_objects.append(obj)
                exact_claimed.add(obj.id)   # 新建对象同样不允许被后续行的模糊匹配抢占
                matched_map[idx] = obj
                created += 1
                # 同步所属仪表盘类型的虚拟指标，保证详情页图表开箱可用（每个类型只同步一次）
                dtype = (obj.device_type or '')
                if dtype and dtype not in synced_dtypes:
                    for dt in _load_dashboard_types():
                        if dt.get('category') == dtype:
                            _sync_virtual_metrics_for_dtype(dt, session)
                            synced_dtypes.add(dtype)
                            break
                _add_event('create', f'自动创建巡检对象「{obj_name}」（位置：{area}）')

            labels = _object_labels(obj)
            status_detail = _build_status_detail(d, labels)
            metrics = {}
            for part in status_detail.split('; '):
                if ': ' in part:
                    k, v = part.split(': ', 1)
                    metrics[k.strip()] = v.strip()
            metrics_json = json.dumps(metrics, ensure_ascii=False, sort_keys=True)

            # 同一对象同一天已有完全相同的指标 -> 重复导入，跳过
            ts_day = file_timestamp.date()
            if metrics_json in _existing_metrics_keys(session, obj.id, ts_day):
                skipped_dup += 1
                continue

            # 结果判定：优先对象指标阈值，无则按在线率默认规则
            result = _check_metrics_thresholds(dict(metrics), obj.id, session)
            if not result:
                result = _rate_result(d['rate'])

            session.add(InspectionRecord(
                point_id=obj.id,
                object_id=obj.id,
                inspector_id=None,
                result=result,
                status_detail=status_detail,
                metrics=json.dumps(metrics, ensure_ascii=False),
                notes=f'CSV监听自动导入: {source_name}',
                timestamp=file_timestamp,
            ))
            imported += 1
        session.commit()
        if pending_groups:
            queued = _queue_pending(pending_groups, file_timestamp, cfg)
    except Exception as e:
        session.rollback()
        raise
    finally:
        session.close()
    return {'imported': imported, 'created': created, 'skipped_dup': skipped_dup, 'pending': queued}


# ---------------------------------------------------------------- 待确认创建

def _queue_pending(groups, file_timestamp, cfg):
    """把确认模式下无匹配对象的区域写入待确认队列（持久化，重启不丢）。
    按 区域+日期 合并；同一行（数据+时间戳+来源文件）不重复入队。
    """
    day = file_timestamp.date().isoformat()
    custom_name = (cfg.get('object_name') or '').strip()
    dtype = cfg.get('device_type') or DEFAULT_CONFIG['device_type']
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    queued = 0
    messages = []
    with _lock:
        items = _load_json(PENDING_PATH, [])
        items = [it for it in items if isinstance(it, dict)] if isinstance(items, list) else []
        for key, g in groups.items():
            item = next((it for it in items
                         if it.get('area_key') == key and it.get('date') == day), None)
            if item is None:
                item = {
                    'id': uuid.uuid4().hex[:12],
                    'area': g['area'],
                    'area_key': key,
                    'date': day,
                    'obj_name': custom_name or g['area'],
                    'device_type': dtype,
                    'rows': [],
                    'queued_at': now_str,
                }
                items.append(item)
            seen = {(json.dumps(r.get('data'), ensure_ascii=False, sort_keys=True),
                     r.get('ts'), r.get('source')) for r in item.get('rows', [])}
            added = 0
            for r in g['rows']:
                sig = (json.dumps(r.get('data'), ensure_ascii=False, sort_keys=True),
                       r.get('ts'), r.get('source'))
                if sig in seen:
                    continue
                seen.add(sig)
                item.setdefault('rows', []).append(r)
                added += 1
            if added:
                item['updated_at'] = now_str
                queued += added
                messages.append(f"区域「{g['area']}」无匹配对象，{added} 行待确认创建")
        if len(items) > MAX_PENDING_ITEMS:
            dropped = len(items) - MAX_PENDING_ITEMS
            del items[:dropped]
            messages.append(f'待确认队列超出上限 {MAX_PENDING_ITEMS}，丢弃最旧 {dropped} 项')
        _save_json(PENDING_PATH, items)
    for msg in messages:
        _add_event('pending', msg)
    return queued


def confirm_pending(item_id=None, confirm_all=False):
    """确认创建：为待确认区域建对象并导入其挂起的数据行。
    若期间对象已被手工创建/改名命中，则直接匹配导入，不建重复对象。
    """
    with _lock:
        items = _load_json(PENDING_PATH, [])
        items = [it for it in items if isinstance(it, dict)] if isinstance(items, list) else []
        if confirm_all:
            chosen = items
            rest = []
        else:
            chosen = [it for it in items if it.get('id') == item_id]
            chosen_ids = {it.get('id') for it in chosen}
            rest = [it for it in items if it.get('id') not in chosen_ids]
        if not chosen:
            return {'ok': False, 'error': '待确认项不存在或已处理'}
        _save_json(PENDING_PATH, rest)

    totals = {'imported': 0, 'created': 0, 'skipped_dup': 0}
    errors = []
    failed = []
    for it in chosen:
        # 用入队时的名称/类型提案；强制走创建路径（不再二次挂起）
        cfg = dict(load_config())
        cfg['auto_create_objects'] = True
        cfg['confirm_create_objects'] = False
        cfg['object_name'] = it.get('obj_name') or it.get('area') or ''
        cfg['device_type'] = it.get('device_type') or DEFAULT_CONFIG['device_type']
        groups = {}
        for r in it.get('rows', []):
            groups.setdefault((r.get('ts'), r.get('source')), []).append(r)
        try:
            for (ts, source), rows in groups.items():
                st = import_aggregated_rows(
                    [r['data'] for r in rows],
                    source or '待确认导入',
                    datetime.fromisoformat(ts),
                    cfg,
                )
                for k in totals:
                    totals[k] += st.get(k, 0)
        except Exception as e:
            logger.exception(f'待确认创建失败: {e}')
            errors.append(f"「{it.get('area')}」{e}")
            failed.append(it)
    if failed:
        # 导入失败的项放回队列，避免数据丢失（已入库的行有按天去重保护）
        with _lock:
            items = _load_json(PENDING_PATH, [])
            items = [it for it in items if isinstance(it, dict)] if isinstance(items, list) else []
            items.extend(failed)
            _save_json(PENDING_PATH, items)
    if errors:
        return {'ok': False, 'error': '；'.join(errors), **totals}
    _add_event('import', f"待确认创建完成：导入 {totals['imported']} 条记录（新建对象 {totals['created']}）")
    return {'ok': True, 'confirmed': len(chosen), **totals}


def ignore_pending(item_id):
    """忽略一条待确认创建（对应数据行不导入）"""
    with _lock:
        items = _load_json(PENDING_PATH, [])
        items = [it for it in items if isinstance(it, dict)] if isinstance(items, list) else []
        target = next((it for it in items if it.get('id') == item_id), None)
        if target is None:
            return {'ok': False, 'error': '待确认项不存在或已处理'}
        items = [it for it in items if it is not target]
        _save_json(PENDING_PATH, items)
    _add_event('skip', f"已忽略待确认区域「{target.get('area')}」（{len(target.get('rows', []))} 行不导入）")
    return {'ok': True}


# ---------------------------------------------------------------- 扫描

def _list_candidate_files(cfg):
    watch_dir = Path(cfg.get('watch_dir') or '')
    if not watch_dir.is_dir():
        return []
    pattern = cfg.get('file_pattern') or '*.csv'
    try:
        return sorted(
            p for p in watch_dir.glob(pattern)
            if p.is_file() and not p.name.startswith('~$') and p.suffix.lower() == '.csv'
        )
    except OSError as e:
        logger.warning(f'扫描目录失败: {e}')
        return []


def scan_once():
    """执行一轮扫描：导入稳定的新文件。返回 {scanned, imported, created, skipped_dup, errors}"""
    cfg = load_config()
    result = {'scanned': 0, 'imported': 0, 'created': 0, 'skipped_dup': 0, 'pending': 0, 'errors': 0, 'files': []}
    if not cfg.get('enabled') and not cfg.get('watch_dir'):
        return result

    watch_dir = Path(cfg.get('watch_dir') or '')
    if not watch_dir.is_dir():
        return result

    state = _load_json(STATE_PATH, {'processed': []})
    processed_keys = {p.get('key') for p in state.get('processed', []) if isinstance(p, dict)}

    candidates = _list_candidate_files(cfg)
    for path in candidates:
        result['scanned'] += 1
        try:
            stat = path.stat()
        except OSError:
            continue
        key = f'{path.name}|{stat.st_size}|{int(stat.st_mtime)}'
        if key in processed_keys:
            continue

        # 文件可能仍在写入：连续 STABLE_CHECKS 次扫描大小/mtime 一致才导入
        prev = _stable_files.get(str(path))
        if not prev or prev[0] != stat.st_size or prev[1] != stat.st_mtime:
            _stable_files[str(path)] = (stat.st_size, stat.st_mtime, 1)
            continue
        count = prev[2] + 1
        _stable_files[str(path)] = (stat.st_size, stat.st_mtime, count)
        if count < STABLE_CHECKS:
            continue

        timestamp = datetime.fromtimestamp(stat.st_mtime)
        try:
            rows = _read_csv_rows(path)
            parsed = parse_aggregated_rows(rows)
            if parsed is None:
                raise ValueError('未识别出「区域汇总」表头（需要 在线率 + 总数/在线数 列）')
            if not parsed:
                raise ValueError('文件中没有可导入的数据行')

            stats = import_aggregated_rows(parsed, path.name, timestamp, cfg)
            result['imported'] += stats['imported']
            result['created'] += stats['created']
            result['skipped_dup'] += stats['skipped_dup']
            result['pending'] += stats.get('pending', 0)
            result['files'].append({'name': path.name, **stats})
            if stats.get('pending') and not stats['imported']:
                _add_event('import', f"已解析 {path.name}：{stats['pending']} 行待确认创建对象")
            else:
                extra = f"，待确认 {stats['pending']}" if stats.get('pending') else ''
                _add_event(
                    'import',
                    f"已导入 {path.name}：{stats['imported']} 条记录"
                    f"（新建对象 {stats['created']}，重复跳过 {stats['skipped_dup']}{extra}）",
                )
            _finish_file(path, watch_dir, cfg, state, key, stats, timestamp, error=None)
        except Exception as e:
            result['errors'] += 1
            result['files'].append({'name': path.name, 'error': str(e)})
            _add_event('error', f'导入 {path.name} 失败：{e}')
            _finish_file(path, watch_dir, cfg, state, key, None, timestamp, error=str(e))

    state['last_scan_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    _save_json(STATE_PATH, state)
    return result


def _finish_file(path, watch_dir, cfg, state, key, stats, timestamp, error):
    """导入完成后：登记已处理并把文件移入 processed/（或 failed/）子目录"""
    processed_keys = {p.get('key') for p in state.get('processed', []) if isinstance(p, dict)}
    state.setdefault('processed', []).append({
        'key': key,
        'name': path.name,
        'at': timestamp.strftime('%Y-%m-%d %H:%M:%S'),
        'imported': (stats or {}).get('imported', 0),
        'error': error,
    })
    del state['processed'][:-MAX_PROCESSED_RECORDS]

    if cfg.get('move_processed', True):
        subdir = watch_dir / ('failed' if error else 'processed')
        try:
            subdir.mkdir(exist_ok=True)
            target = subdir / path.name
            if target.exists():
                target = subdir / f"{path.stem}_{datetime.now().strftime('%Y%m%d%H%M%S')}{path.suffix}"
            path.replace(target)
        except OSError as e:
            _add_event('warn', f'{path.name} 处理完成但移动失败（若文件未变不会重复导入）：{e}')
        else:
            # 文件已移走，清除稳定性计数
            _stable_files.pop(str(path), None)


# ---------------------------------------------------------------- 后台线程

def _watch_loop():
    logger.info('CSV 文件夹监听线程已启动')
    while True:
        try:
            cfg = load_config()
            if cfg.get('enabled') and cfg.get('watch_dir'):
                scan_once()
            else:
                with _lock:
                    _stable_files.clear()
        except Exception as e:
            logger.exception(f'CSV 监听扫描异常: {e}')
            _add_event('error', f'扫描异常：{e}')
        time.sleep(max(5, cfg.get('interval') or 15))


def start_watcher():
    """启动后台监听线程（幂等；随应用启动调用）"""
    global _thread_started
    if _thread_started:
        return False
    with _lock:
        if _thread_started:
            return False
        _thread_started = True
    t = threading.Thread(target=_watch_loop, name='csv-watch', daemon=True)
    t.start()
    return True


def get_status():
    """给状态 API 用的运行时信息"""
    cfg = load_config()
    state = _load_json(STATE_PATH, {'processed': []})
    pending_confirm = _load_json(PENDING_PATH, [])
    if not isinstance(pending_confirm, list):
        pending_confirm = []
    watch_dir = Path(cfg.get('watch_dir') or '')
    with _lock:
        pending_stable = {k: v[2] for k, v in _stable_files.items()}
    pending = []
    if watch_dir.is_dir():
        for p in _list_candidate_files(cfg):
            try:
                stat = p.stat()
                key = f'{p.name}|{stat.st_size}|{int(stat.st_mtime)}'
                pending.append({
                    'name': p.name,
                    'size': stat.st_size,
                    'mtime': datetime.fromtimestamp(stat.st_mtime).strftime('%Y-%m-%d %H:%M:%S'),
                    'known': key in {x.get('key') for x in state.get('processed', []) if isinstance(x, dict)},
                })
            except OSError:
                continue
    return {
        'config': cfg,
        'config_path': str(CONFIG_PATH),
        'thread_started': _thread_started,
        'watch_dir': cfg.get('watch_dir') or '',
        'dir_exists': watch_dir.is_dir(),
        'last_scan_at': state.get('last_scan_at'),
        'processed_count': len(state.get('processed', [])),
        'processed_recent': list(reversed(state.get('processed', [])[-20:])),
        'pending_confirmations': pending_confirm,
        'pending_confirm_count': len(pending_confirm),
        'pending_files': pending,
        'stability_checks': pending_stable,
        'events': list(_events),
    }
