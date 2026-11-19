"""子系统接口与网络端口连通性探针

用于无公开 HTTP 业务接口的专有安防/视频子系统（如海康 CVR、NVR、流媒体网关等），
通过 TCP 端口探针检测其底层服务（如海康 SDK 8000、RTSP 554、ISAPI 80 等）的活跃状态与时延。
"""

import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor

# 常见安防/存储/服务设备常用预设端口
PRESETS = {
    'hikvision': {
        'name': '海康威视 CVR / NVR / 摄像头',
        'ports': [
            {'port': 8000, 'desc': '海康私有 SDK 控制端口 (主服务)'},
            {'port': 554, 'desc': 'RTSP 视频流传输端口'},
            {'port': 80, 'desc': 'HTTP Web/ISAPI 管理端口'},
            {'port': 443, 'desc': 'HTTPS 安全管理端口'},
        ]
    },
    'dahua': {
        'name': '大华 NVR / 存储服务器 / 摄像头',
        'ports': [
            {'port': 37777, 'desc': '大华私有 TCP 服务端口'},
            {'port': 554, 'desc': 'RTSP 视频流传输端口'},
            {'port': 80, 'desc': 'HTTP Web 管理端口'},
        ]
    },
    'uniview': {
        'name': '宇视 NVR / 视频设备',
        'ports': [
            {'port': 80, 'desc': 'HTTP Web 管理端口'},
            {'port': 554, 'desc': 'RTSP 视频流端口'},
            {'port': 8800, 'desc': '宇视私有信令端口'},
        ]
    },
    'storage': {
        'name': '存储与通用服务器',
        'ports': [
            {'port': 445, 'desc': 'SMB 共享存储'},
            {'port': 2049, 'desc': 'NFS 存储挂载'},
            {'port': 22, 'desc': 'SSH 远程管理'},
            {'port': 3389, 'desc': 'RDP 远程桌面'},
        ]
    }
}


def _parse_ports(ports_part, default=8000):
    """解析端口段字符串为合法端口列表（无有效端口时回退默认值）"""
    ports = []
    for p in re.split(r'[,，;；\s]+', ports_part or ''):
        p = p.strip()
        if p.isdigit():
            port_num = int(p)
            if 1 <= port_num <= 65535:
                ports.append(port_num)
    return ports or [default]


def parse_target(target_str):
    """解析 target 字符串为 (host, port) 列表。
    支持输入如：
      192.168.1.64:8000
      192.168.1.64:8000,554,80
      http://192.168.1.64:8000
      [2001:db8::1]:8000 （IPv6 需用方括号）
      192.168.1.64 (未指定端口时默认 8000)
    """
    if not target_str:
        return []
    s = target_str.strip()
    s = re.sub(r'^https?://', '', s, flags=re.IGNORECASE)
    s = s.split('/')[0].strip()
    if not s:
        return []

    # IPv6 字面量：[2001:db8::1] 或 [2001:db8::1]:8000,554
    m = re.match(r'^\[(.+)\](?::(.*))?$', s)
    if m:
        return [(m.group(1).strip(), p) for p in _parse_ports(m.group(2))]

    # 不带方括号的裸 IPv6（多个冒号且只含十六进制/冒号字符）：无法携带端口，整体视为主机
    if s.count(':') > 1 and re.fullmatch(r'[0-9a-fA-F:]+', s):
        return [(s, 8000)]

    if ':' in s:
        host, ports_part = s.split(':', 1)
        return [(host.strip(), p) for p in _parse_ports(ports_part)]

    return [(s.strip(), 8000)]


def probe_single(host, port, timeout=2.0):
    """单端口 TCP 探测，测量响应时延 RTT (毫秒)。create_connection 自动适配 IPv4/IPv6"""
    t0 = time.perf_counter()
    target_label = f'{host}:{port}'
    sock = None
    try:
        sock = socket.create_connection((host, int(port)), timeout=timeout)
        latency = (time.perf_counter() - t0) * 1000
        return {
            'target': target_label,
            'host': host,
            'port': int(port),
            'ok': True,
            'status': 'active',
            'status_label': '活跃',
            'latency_ms': round(latency, 2),
            'error': None
        }
    except socket.timeout:
        return {
            'target': target_label,
            'host': host,
            'port': int(port),
            'ok': False,
            'status': 'timeout',
            'status_label': '连接超时',
            'latency_ms': None,
            'error': f'连接超时（超过 {timeout} 秒无响应）'
        }
    except ConnectionRefusedError:
        return {
            'target': target_label,
            'host': host,
            'port': int(port),
            'ok': False,
            'status': 'refused',
            'status_label': '连接被拒',
            'latency_ms': None,
            'error': '连接被拒绝（主机可能在线但该服务端口未启动）'
        }
    except Exception as e:
        err_msg = str(e)
        if '10051' in err_msg or '10065' in err_msg:
            status_label = '网络不可达'
        elif '10061' in err_msg:
            status_label = '连接被拒'
        else:
            status_label = '探测失败'
        return {
            'target': target_label,
            'host': host,
            'port': int(port),
            'ok': False,
            'status': 'error',
            'status_label': status_label,
            'latency_ms': None,
            'error': err_msg
        }
    finally:
        if sock:
            try:
                sock.close()
            except Exception:
                pass


def probe_targets(targets, timeout=2.0, max_workers=10):
    """批量并发探测多个目标"""
    probe_items = []
    for item in targets:
        if isinstance(item, tuple) and len(item) == 2:
            probe_items.append(item)
        elif isinstance(item, str):
            probe_items.extend(parse_target(item))
        elif isinstance(item, dict):
            h = item.get('host')
            p = item.get('port')
            if h and p:
                probe_items.append((h, int(p)))

    if not probe_items:
        return {'results': [], 'summary': {'total': 0, 'active': 0, 'offline': 0, 'rate': 0.0}}

    results = []
    with ThreadPoolExecutor(max_workers=min(max_workers, len(probe_items) or 1)) as executor:
        futures = [executor.submit(probe_single, host, port, timeout) for host, port in probe_items]
        for f in futures:
            results.append(f.result())

    active_count = sum(1 for r in results if r['ok'])
    total_count = len(results)
    offline_count = total_count - active_count

    return {
        'results': results,
        'summary': {
            'total': total_count,
            'active': active_count,
            'offline': offline_count,
            'rate': round(active_count / total_count * 100, 2) if total_count else 0.0
        }
    }
