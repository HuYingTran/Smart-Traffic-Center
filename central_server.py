import socket
import threading
import json
import time
import os

from config import HOST, PORT

# Lưu trạng thái tất cả nút giao
# nodes[node_id] = {
#   "conn": socket,
#   "addr": (ip, port),
#   "last_seen": ts_server,        # thời điểm server nhận gói gần nhất
#   "client_ts": ts_client or None,# timestamp client gửi lên
#   "status": {...},               # trạng thái đèn + timer
#   "mode": "AUTO"/"MANUAL",
#   "meta": {                      # thông tin cấu hình client + trung tâm chỉnh sửa
#       "intersection_name": str,
#       "coords": {"lat": float, "lon": float},
#       "directions": {"N": str, "S": str, "E": str, "W": str},
#       "mac": str,
#       "camera": {"snapshot": str, "stream": str},      # camera chính (giữ để tương thích)
#       "cameras": [                                        # danh sách nhiều camera
#           {"name": str, "snapshot": str, "stream": str},
#           ...
#       ],
#       "cycle": {"ns_green": int, "ns_yellow": int, "ew_green": int, "ew_yellow": int},
#   }
# }
nodes = {}
lock = threading.Lock()
NODES_SNAPSHOT_PATH = os.path.join(os.path.dirname(__file__), "nodes_state.json")


def _save_nodes_to_disk_locked() -> None:
    """Lưu snapshot node (không lưu socket connection) để khôi phục sau khi restart."""
    data = {}
    for node_id, info in nodes.items():
        data[node_id] = {
            "addr": info.get("addr", ("-", "-")),
            "last_seen": info.get("last_seen", 0),
            "client_ts": info.get("client_ts"),
            "status": info.get("status", {}),
            "mode": info.get("mode", "AUTO"),
            "meta": info.get("meta", {}),
            "traffic_status": info.get("traffic_status", "NORMAL"),
            "traffic_note": info.get("traffic_note", ""),
        }

    tmp_path = NODES_SNAPSHOT_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, NODES_SNAPSHOT_PATH)


def _load_nodes_from_disk() -> None:
    if not os.path.exists(NODES_SNAPSHOT_PATH):
        return

    try:
        with open(NODES_SNAPSHOT_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        print(f"[WARN] Không đọc được snapshot nodes: {e}")
        return

    if not isinstance(data, dict):
        return

    with lock:
        for node_id, info in data.items():
            if not isinstance(info, dict):
                continue
            addr = info.get("addr", ("-", "-"))
            if isinstance(addr, list):
                addr = tuple(addr)
            elif not isinstance(addr, tuple):
                addr = ("-", "-")

            nodes[node_id] = {
                "conn": None,
                "addr": addr,
                "last_seen": info.get("last_seen", 0),
                "client_ts": info.get("client_ts"),
                "status": info.get("status", {}),
                "mode": info.get("mode", "AUTO"),
                "meta": info.get("meta", {}),
                "traffic_status": info.get("traffic_status", "NORMAL"),
                "traffic_note": info.get("traffic_note", ""),
            }


_load_nodes_from_disk()


def send_json(conn, data: dict) -> None:
    msg = json.dumps(data) + "\n"
    conn.sendall(msg.encode("utf-8"))


def handle_client(conn: socket.socket, addr) -> None:
    node_id = None
    buf = ""
    try:
        while True:
            data = conn.recv(1024)
            if not data:
                break
            buf += data.decode("utf-8")
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    print(f"[WARN] JSON lỗi từ {addr}: {line}")
                    continue

                mtype = msg.get("type")

                if mtype == "register":
                    node_id = msg.get("node_id") or f"node_{addr[0]}_{addr[1]}"
                    with lock:
                        # Tạo mới hoặc cập nhật node, giữ lại các cấu hình đã chỉnh sửa ở server (tên nút, hướng, chu kỳ, camera, traffic...)
                        existing = nodes.get(node_id, {})
                        existing_meta = existing.get("meta", {})
                        nodes[node_id] = {
                            "conn": conn,
                            "addr": addr,
                            "last_seen": time.time(),
                            "client_ts": msg.get("timestamp"),
                            "status": msg.get("status", {}),
                            "mode": existing.get("mode", "AUTO"),
                            "meta": {
                                # Ưu tiên giá trị đã chỉnh trên server, nếu chưa có mới dùng giá trị client gửi
                                "intersection_name": existing_meta.get("intersection_name", msg.get("intersection_name", node_id)),
                                "coords": msg.get("coords", existing_meta.get("coords", {})),
                                "directions": existing_meta.get("directions", msg.get("directions", {})),
                                "intersection_type": existing_meta.get("intersection_type", msg.get("intersection_type", "CROSS_4")),
                                "mac": msg.get("mac", existing_meta.get("mac")),
                                "camera": msg.get("camera", existing_meta.get("camera", {})),
                                # Nếu server đã có danh sách cameras thì giữ lại, nếu không thì nhận từ client (nếu có)
                                "cameras": existing_meta.get("cameras") or msg.get("cameras", []),
                                "cycle": existing_meta.get("cycle", msg.get("cycle", {})),
                                "pole_timing": existing_meta.get("pole_timing", msg.get("pole_timing", {})),
                            },
                            # Thông tin tình trạng giao thông & ghi chú do trung tâm thiết lập
                            "traffic_status": existing.get("traffic_status", "NORMAL"),
                            "traffic_note": existing.get("traffic_note", ""),
                        }
                        _save_nodes_to_disk_locked()
                    print(f"[+] Node {node_id} kết nối từ {addr}")
                    # Debug: in thử toàn bộ nodes sau khi register
                    with lock:
                        print(f"[DEBUG] nodes sau register: {list(nodes.keys())}")

                elif mtype == "status" and node_id:
                    with lock:
                        n = nodes.get(node_id)
                        if n:
                            n["last_seen"] = time.time()
                            n["client_ts"] = msg.get("timestamp", n.get("client_ts"))
                            n["status"] = msg.get("lights", {})
                            _save_nodes_to_disk_locked()
                    print(f"[STATUS] {node_id}: {msg.get('lights')} ts={msg.get('timestamp')}")

    except Exception as e:
        print(f"[ERR] client {addr}: {e}")
    finally:
        if node_id:
            with lock:
                n = nodes.get(node_id)
                if n:
                    # Giữ lại node trong bộ nhớ/snapshot để hiển thị offline sau khi restart.
                    n["conn"] = None
                    _save_nodes_to_disk_locked()
        conn.close()
        print(f"[-] Ngắt kết nối {addr}, node={node_id}")


def server_loop() -> None:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((HOST, PORT))
    s.listen(10)
    print(f"[SERVER] Lắng nghe tại {HOST}:{PORT}")

    while True:
        conn, addr = s.accept()
        t = threading.Thread(target=handle_client, args=(conn, addr), daemon=True)
        t.start()


def list_nodes() -> list:
    result = []
    with lock:
        print(f"[DEBUG] list_nodes() gọi, nodes hiện có: {list(nodes.keys())}")
        for nid, info in nodes.items():
            last_seen_age = time.time() - info["last_seen"]
            client_ts = info.get("client_ts")
            if isinstance(client_ts, (int, float)):
                client_time_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(client_ts))
            else:
                client_time_str = "-"

            meta = info.get("meta", {})
            result.append(
                {
                    "node_id": nid,
                    "addr": f"{info['addr'][0]}:{info['addr'][1]}",
                    "last_seen_sec": round(last_seen_age, 1),
                    "status": info.get("status", {}),
                    "mode": info.get("mode", "AUTO"),
                    "client_time": client_time_str,
                    "intersection_name": meta.get("intersection_name", nid),
                    "coords": meta.get("coords"),
                    "directions": meta.get("directions", {}),
                    "mac": meta.get("mac"),
                    "camera": meta.get("camera", {}),
                    "cameras": meta.get("cameras", []),
                    "cycle": meta.get("cycle", {}),
                    "pole_timing": meta.get("pole_timing", {}),
                    "intersection_type": meta.get("intersection_type", "CROSS_4"),
                    "traffic_status": info.get("traffic_status", "NORMAL"),
                    "traffic_note": info.get("traffic_note", ""),
                }
            )
    return result


def set_traffic_info(node_id, status=None, note=None):
    """Cập nhật tình trạng giao thông và ghi chú cho một nút giao."""
    with lock:
        node = nodes.get(node_id)
        if not node:
            return False
        if status is not None:
            node["traffic_status"] = status
        if note is not None:
            node["traffic_note"] = note
        nodes[node_id] = node
        _save_nodes_to_disk_locked()
    return True


def set_node_settings(node_id, intersection_name=None, directions=None, intersection_type=None, coords=None):
    """Cập nhật cấu hình hiển thị cho một nút giao (tên, loại nút, tên các hướng).

    intersection_type: CROSS_4 (ngã tư) hoặc ROUND_5 (vòng xuyến 5 ngả).
    Chỉ lưu trên server để dùng cho giao diện; không ghi ngược về client.
    """
    with lock:
        node = nodes.get(node_id)
        if not node:
            return False

        meta = node.get("meta", {})
        if intersection_name is not None and intersection_name.strip():
            meta["intersection_name"] = intersection_name.strip()
        if intersection_type is not None and intersection_type.strip():
            meta["intersection_type"] = intersection_type.strip()
        if isinstance(directions, dict):
            cur_dirs = meta.get("directions", {}) or {}
            new_dirs = dict(cur_dirs)
            for k in ("N", "S", "E", "W"):
                val = directions.get(k)
                if val is not None and str(val).strip():
                    new_dirs[k] = str(val).strip()
            meta["directions"] = new_dirs
        if isinstance(coords, dict):
            lat = coords.get("lat")
            lon = coords.get("lon")
            if lat is not None and lon is not None:
                meta["coords"] = {"lat": float(lat), "lon": float(lon)}
        node["meta"] = meta
        nodes[node_id] = node
        _save_nodes_to_disk_locked()
    return True


def set_cycle_settings(node_id, cycle=None):
    """Cập nhật cấu hình chu kỳ đèn cho một nút giao.

    cycle: dict với các khóa tùy chọn như ns_green, ns_yellow, ew_green, ew_yellow (giây).
    """
    if not cycle:
        return False
    with lock:
        info = nodes.get(node_id)
        if not info:
            return False
        meta = info.setdefault("meta", {})
        current_cycle = meta.get("cycle", {}) or {}
        current_cycle.update({k: v for k, v in cycle.items() if v is not None})
        meta["cycle"] = current_cycle
        _save_nodes_to_disk_locked()
        return True


def set_pole_timing_settings(node_id, pole_timing=None):
    """Cập nhật cấu hình chu kỳ theo từng trụ p1..p4."""
    if not pole_timing or not isinstance(pole_timing, dict):
        return False

    with lock:
        info = nodes.get(node_id)
        if not info:
            return False

        meta = info.setdefault("meta", {})
        current = meta.get("pole_timing", {}) or {}

        for pole_key, conf in pole_timing.items():
            if pole_key not in {"p1", "p2", "p3", "p4"}:
                continue
            if not isinstance(conf, dict):
                continue

            existing = current.get(pole_key, {}) or {}
            merged = dict(existing)
            for key in ("sg", "sy", "sr", "lr1", "lg", "ly", "lr2", "leftEnabled"):
                if key in conf and conf[key] is not None:
                    merged[key] = conf[key]
            current[pole_key] = merged

        if not current:
            return False

        meta["pole_timing"] = current
        _save_nodes_to_disk_locked()
        return True


def set_camera_settings(node_id, camera=None):
    """Cập nhật cấu hình camera cho một nút giao.

    Hỗ trợ cả dạng một camera (dict) và nhiều camera (list of dict).
    """
    if not camera:
        return False
    with lock:
        info = nodes.get(node_id)
        if not info:
            return False
        meta = info.setdefault("meta", {})

        # Nhiều camera: ghi vào meta["cameras"], đồng thời đặt camera đầu tiên vào meta["camera"] để tương thích
        if isinstance(camera, list):
            clean_list = []
            for cam in camera:
                if not isinstance(cam, dict):
                    continue
                # Bỏ các camera trống hoàn toàn
                name = (cam.get("name") or "").strip()
                snap = (cam.get("snapshot") or "").strip()
                stream = (cam.get("stream") or "").strip()
                if not (name or snap or stream):
                    continue
                clean_list.append({"name": name, "snapshot": snap, "stream": stream})

            if not clean_list:
                return False

            meta["cameras"] = clean_list
            # camera chính = phần tử đầu
            meta["camera"] = {
                "snapshot": clean_list[0].get("snapshot"),
                "stream": clean_list[0].get("stream"),
            }
        else:
            # Dạng cũ: một camera dict
            current_cam = meta.get("camera", {}) or {}
            current_cam.update({k: v for k, v in camera.items() if v is not None})
            meta["camera"] = current_cam

        _save_nodes_to_disk_locked()
        return True


def upsert_node_heartbeat(node_id, lights=None, timestamp=None, mode=None, meta=None):
    """Tạo/cập nhật node từ heartbeat HTTP (không cần socket connection)."""
    with lock:
        info = nodes.get(node_id)
        now = time.time()

        if not info:
            info = {
                "conn": None,
                "addr": ("http", "heartbeat"),
                "last_seen": now,
                "client_ts": timestamp,
                "status": lights or {},
                "mode": (mode or "AUTO").upper(),
                "meta": {
                    "intersection_name": node_id,
                    "coords": {},
                    "directions": {},
                    "intersection_type": "CROSS_4",
                    "mac": None,
                    "camera": {},
                    "cameras": [],
                    "cycle": {},
                    "pole_timing": {},
                },
                "traffic_status": "NORMAL",
                "traffic_note": "",
            }
            nodes[node_id] = info
        else:
            info["last_seen"] = now
            if timestamp is not None:
                info["client_ts"] = timestamp
            if lights is not None:
                info["status"] = lights
            if mode:
                info["mode"] = str(mode).upper()

        if isinstance(meta, dict):
            node_meta = info.setdefault("meta", {})
            for key in ("intersection_name", "coords", "directions", "intersection_type", "mac", "camera", "cameras", "cycle", "pole_timing"):
                if key in meta and meta[key] is not None:
                    node_meta[key] = meta[key]

        _save_nodes_to_disk_locked()
        return True


def set_node_mode(node_id, mode):
    """Cập nhật mode trong bộ nhớ server để client pull config có thể nhận thay đổi."""
    if not mode:
        return False
    with lock:
        info = nodes.get(node_id)
        if not info:
            return False
        info["mode"] = str(mode).upper()
        _save_nodes_to_disk_locked()
    return True


def send_command(node_id: str, cmd: dict) -> bool:
    with lock:
        info = nodes.get(node_id)
        if not info:
            return False
        if not info.get("conn"):
            return False
        try:
            send_json(info["conn"], cmd)
            if cmd.get("type") == "mode":
                info["mode"] = cmd.get("mode", info.get("mode", "AUTO"))
                _save_nodes_to_disk_locked()
            return True
        except Exception as e:
            print(f"[ERR] gửi lệnh tới {node_id}: {e}")
            return False


def operator_cli() -> None:
    print("\n=== Bảng điều khiển dòng lệnh (tùy chọn) ===")
    print("lệnh:")
    print("  list")
    print("  mode <node_id> AUTO|MANUAL")
    print("  set <node_id> NS_color EW_color (RED/YELLOW/GREEN)")
    while True:
        try:
            line = input("> ").strip()
        except EOFError:
            break
        except KeyboardInterrupt:
            print("\nThoát CLI")
            break

        if not line:
            continue
        parts = line.split()
        if parts[0] == "list":
            for n in list_nodes():
                print(n)
        elif parts[0] == "mode" and len(parts) == 3:
            _, nid, mode = parts
            ok = send_command(nid, {"type": "mode", "mode": mode.upper()})
            if not ok:
                print("Node không tồn tại hoặc đã mất kết nối")
        elif parts[0] == "set" and len(parts) == 4:
            _, nid, ns, ew = parts
            lights = {"NS": ns.upper(), "EW": ew.upper()}
            ok = send_command(nid, {"type": "set_lights", "lights": lights})
            if not ok:
                print("Node không tồn tại hoặc đã mất kết nối")
        else:
            print("Lệnh không hợp lệ")


if __name__ == "__main__":
    threading.Thread(target=server_loop, daemon=True).start()
    operator_cli()
