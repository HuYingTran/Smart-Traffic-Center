import threading
import os
import sqlite3
from functools import wraps

from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, session, abort

from central_server import (
    list_nodes,
    send_command,
    server_loop,
    set_traffic_info,
    set_node_settings,
    set_cycle_settings,
    set_pole_timing_settings,
    set_camera_settings,
    upsert_node_heartbeat,
    set_node_mode,
)

app = Flask(__name__)
app.secret_key = "traffic_secret_key"  # dùng cho session + flash message, nên đổi khi triển khai thật

DB_PATH = os.path.join(os.path.dirname(__file__), "users.db")
config_lock = threading.Lock()
node_config_versions = {}


def get_config_version(node_id: str) -> int:
    with config_lock:
        return node_config_versions.get(node_id, 1)


def bump_config_version(node_id: str) -> int:
    with config_lock:
        current = node_config_versions.get(node_id, 1)
        node_config_versions[node_id] = current + 1
        return node_config_versions[node_id]


def is_config_changed(node_id: str, client_version) -> bool:
    try:
        cv = int(client_version)
    except (TypeError, ValueError):
        cv = 0
    return cv < get_config_version(node_id)


def get_db_connection():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_user_db():
    """Khởi tạo bảng users, tạo tài khoản admin/admin nếu chưa có."""

    from werkzeug.security import generate_password_hash

    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                username TEXT PRIMARY KEY,
                password TEXT NOT NULL
            )
            """
        )
        # Nếu chưa có admin thì tạo mặc định
        cur.execute("SELECT COUNT(*) AS c FROM users WHERE username = ?", ("admin",))
        row = cur.fetchone()
        if not row or row["c"] == 0:
            cur.execute(
                "INSERT INTO users (username, password) VALUES (?, ?)",
                ("admin", generate_password_hash("admin")),
            )
        conn.commit()
    finally:
        conn.close()


def get_user(username: str):
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT username, password FROM users WHERE username = ?", (username,))
        row = cur.fetchone()
        if not row:
            return None
        return {"username": row["username"], "password": row["password"]}
    finally:
        conn.close()


def list_all_users():
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT username, password FROM users ORDER BY username")
        rows = cur.fetchall()
        return {r["username"]: {"password": r["password"]} for r in rows}
    finally:
        conn.close()


def upsert_user(username: str, password_hash: str):
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO users (username, password) VALUES (?, ?) "
            "ON CONFLICT(username) DO UPDATE SET password = excluded.password",
            (username, password_hash),
        )
        conn.commit()
        return True
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def delete_user(username: str):
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM users WHERE username = ?", (username,))
        conn.commit()
        return cur.rowcount > 0
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def login_required(view_func):
    """Decorator đơn giản yêu cầu đăng nhập trước khi truy cập."""

    @wraps(view_func)
    def wrapper(*args, **kwargs):
        if not session.get("user"):
            next_url = request.path
            return redirect(url_for("login", next=next_url))
        return view_func(*args, **kwargs)

    return wrapper


# Cho phép template (HTML) tự reload khi chỉnh sửa mà không cần restart server
app.config["TEMPLATES_AUTO_RELOAD"] = True

# Cấu hình tên các hướng đi cho từng nút giao
# Bạn có thể sửa dict này để đặt tên đường thực tế
NODE_DIRECTIONS = {
    # Ví dụ cho node "nga_tu_1"
    "nga_tu_1": {
        "N": "Đường phía Bắc",
        "S": "Đường phía Nam",
        "E": "Đường phía Đông",
        "W": "Đường phía Tây",
    }
}


@app.route("/login", methods=["GET", "POST"])
def login():
    from werkzeug.security import check_password_hash

    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""

        user = get_user(username)
        if user and check_password_hash(user.get("password", ""), password):
            session["user"] = username
            flash("Đăng nhập thành công", "success")
            next_url = request.args.get("next") or url_for("index")
            return redirect(next_url)
        else:
            flash("Sai tên đăng nhập hoặc mật khẩu", "error")

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.pop("user", None)
    flash("Đã đăng xuất", "success")
    return redirect(url_for("login"))


@app.route("/users", methods=["GET", "POST"])
@login_required
def manage_users():
    """Quản lý tài khoản đăng nhập (chỉ cho admin)."""

    current_user = session.get("user")
    if current_user != "admin":
        abort(403)

    if request.method == "POST":
        action = request.form.get("action") or ""
        target = (request.form.get("username") or "").strip()

        from werkzeug.security import generate_password_hash

        if action == "create_or_update":
            password = request.form.get("password") or ""
            if not target or not password:
                flash("Cần nhập đầy đủ tên đăng nhập và mật khẩu", "error")
            else:
                ok = upsert_user(target, generate_password_hash(password))
                if ok:
                    flash("Đã lưu tài khoản", "success")
                else:
                    flash("Không ghi được tài khoản vào cơ sở dữ liệu", "error")
        elif action == "delete":
            if target == "admin":
                flash("Không được xóa tài khoản admin mặc định", "error")
            else:
                ok = delete_user(target)
                if ok:
                    flash("Đã xóa tài khoản", "success")
                else:
                    flash("Không xóa được tài khoản trong cơ sở dữ liệu", "error")

    users = list_all_users()
    return render_template("users.html", users=users, current_user=session.get("user"))


@app.route("/")
@login_required
def index():
    nodes = list_nodes()
    # Log đơn giản để kiểm tra số node nhìn thấy từ web
    print(f"[WEB] index() thấy {len(nodes)} node")
    return render_template("dashboard.html", nodes=nodes)


@app.route("/api/nodes")
@login_required
def api_nodes():
    """API JSON trả về toàn bộ danh sách node để trang home cập nhật realtime mà không reload."""
    nodes = list_nodes()
    return jsonify(nodes)


def find_node(node_id: str):
    """Tìm một node theo node_id trong danh sách hiện tại."""
    nodes = list_nodes()
    for n in nodes:
        if n["node_id"] == node_id:
            return n
    return None


@app.route("/api/node/<node_id>/heartbeat", methods=["POST"])
def esp32_heartbeat(node_id):
    """ESP32 gửi trạng thái 1s/lần; server trả về có cần lấy config mới hay không."""
    payload = request.get_json(silent=True) or {}

    lights = payload.get("lights")
    if lights is None and "status" in payload:
        lights = payload.get("status")

    # Hỗ trợ payload mới: p1..p4 là chu kỳ theo từng trụ gửi kèm heartbeat
    pole_timing = {}
    for pole_key in ("p1", "p2", "p3", "p4"):
        pole_conf = payload.get(pole_key)
        if isinstance(pole_conf, dict):
            pole_timing[pole_key] = pole_conf

    # Nếu heartbeat không có lights/status nhưng có p1..p4 thì giữ status dạng p1..p4
    if lights is None and pole_timing:
        lights = pole_timing

    meta_updates = {}
    for key in ("intersection_name", "coords", "directions", "intersection_type", "mac", "camera", "cameras", "cycle", "pole_timing"):
        if key in payload:
            meta_updates[key] = payload.get(key)

    # Hỗ trợ payload mới: position {lat, lon, name}
    position = payload.get("position")
    if isinstance(position, dict):
        lat = position.get("lat")
        lon = position.get("lon")
        name = position.get("name")

        if lat is not None and lon is not None:
            try:
                meta_updates["coords"] = {"lat": float(lat), "lon": float(lon)}
            except (TypeError, ValueError):
                pass

        if isinstance(name, str) and name.strip():
            meta_updates["intersection_name"] = name.strip()

    if pole_timing:
        meta_updates["pole_timing"] = pole_timing

    upsert_node_heartbeat(
        node_id=node_id,
        lights=lights,
        timestamp=payload.get("timestamp"),
        mode=payload.get("mode"),
        meta=meta_updates,
    )

    current_version = get_config_version(node_id)
    return jsonify(
        {
            "ok": True,
            "node_id": node_id,
            "config_changed": is_config_changed(node_id, payload.get("config_version")),
            "config_version": current_version,
        }
    )


@app.route("/api/node/<node_id>/config")
def esp32_get_config(node_id):
    """ESP32 gọi khi config_changed=true để lấy cấu hình mới nhất."""
    # Tìm node
    node = None
    try:
        from central_server import list_nodes
        nodes = list_nodes()
        for n in nodes:
            if n["node_id"] == node_id:
                node = n
                break
    except Exception as e:
        return jsonify({"error": "internal-error", "detail": str(e)}), 500

    if not node:
        return jsonify({"error": "not-found"}), 404

    # Lấy thông tin timing từng trụ (p1, p2, p3, p4)
    status = node.get("status", {})
    pole_timing = node.get("pole_timing", {}) or {}
    # Nếu status không đủ, trả về giá trị mặc định
    p_keys = ["p1", "p2", "p3", "p4"]
    poles = {}
    for pk in p_keys:
        poles[pk] = pole_timing.get(pk) or status.get(pk, {
            "sg": 10, "sy": 2, "sr": 8, "lr1": 1, "lg": 3, "ly": 1, "lr2": 1, "leftEnabled": 1
        })

    # Chế độ điều khiển
    mode = node.get("mode", "AUTO")

    # Thông tin bản đồ
    map_info = {
        "name": node.get("intersection_name", node_id),
        "lat": None,
        "lon": None
    }
    coords = node.get("coords")
    if coords:
        map_info["lat"] = coords.get("lat")
        map_info["lon"] = coords.get("lon")

    result = {
        **poles,
        "mode": mode,
        "map": map_info,
        "directions": node.get("directions", {}),
        "intersection_type": node.get("intersection_type", "CROSS_4"),
        "cycle": node.get("cycle", {}),
        "camera": node.get("camera", {}),
        "cameras": node.get("cameras", []),
        "config_version": get_config_version(node_id),
    }
    return jsonify(result)


@app.route("/api/node/<node_id>/status")
@login_required
def api_node_status(node_id):
    """API JSON trả về trạng thái node để trang chi tiết cập nhật realtime không reload toàn bộ."""
    node = find_node(node_id)
    if not node:
        return jsonify({"error": "not-found"}), 404
    return jsonify(node)


@app.route("/node/<node_id>/mode", methods=["POST"])
@login_required
def change_mode(node_id):
    mode = request.form.get("mode", "AUTO").upper()
    ok_local = set_node_mode(node_id, mode)
    ok = send_command(node_id, {"type": "mode", "mode": mode})
    if ok_local:
        bump_config_version(node_id)
    if not ok_local:
        flash("Không tìm thấy node để cập nhật mode", "error")
    elif not ok:
        flash("Không gửi được lệnh (node có thể đã mất kết nối)", "error")
    else:
        flash(f"Đã gửi lệnh đổi chế độ {mode} cho {node_id}", "success")
    return redirect(url_for("index"))


@app.route("/node/<node_id>/set", methods=["POST"])
@login_required
def set_lights(node_id):
    # Điều khiển tay từng cột đèn theo 4 hướng N, S, E, W
    colors = {}
    for key in ("N", "S", "E", "W"):
        val = (request.form.get(key) or "").upper().strip()
        if val in {"RED", "YELLOW", "GREEN"}:
            colors[key] = val

    if not colors:
        flash("Không có giá trị màu hợp lệ để gửi", "error")
        return redirect(url_for("node_detail", node_id=node_id))

    lights = colors
    ok = send_command(node_id, {"type": "set_lights", "lights": lights})
    if not ok:
        flash("Không gửi được lệnh (node có thể đã mất kết nối)", "error")
    else:
        flash(f"Đã gửi lệnh set lights {lights} cho {node_id}", "success")
    # Quay lại trang chi tiết nút giao để tiếp tục thao tác
    return redirect(url_for("node_detail", node_id=node_id))


@app.route("/node/<node_id>")
@login_required
def node_detail(node_id):
    """Trang chi tiết một nút giao, hiển thị sơ đồ map đơn giản."""
    node = find_node(node_id)
    if not node:
        flash("Node không tồn tại hoặc đã mất kết nối", "error")
        return redirect(url_for("index"))

    # Ưu tiên dùng tên hướng node gửi lên, nếu không có thì dùng cấu hình tĩnh hoặc mặc định
    directions_from_node = node.get("directions") or {}
    dirs = {
        "N": directions_from_node.get("N") or NODE_DIRECTIONS.get(node_id, {}).get("N", "Bắc"),
        "S": directions_from_node.get("S") or NODE_DIRECTIONS.get(node_id, {}).get("S", "Nam"),
        "E": directions_from_node.get("E") or NODE_DIRECTIONS.get(node_id, {}).get("E", "Đông"),
        "W": directions_from_node.get("W") or NODE_DIRECTIONS.get(node_id, {}).get("W", "Tây"),
    }

    return render_template("node_detail.html", node=node, dirs=dirs)


@app.route("/node/<node_id>/traffic", methods=["POST"])
@login_required
def update_traffic(node_id):
    status = request.form.get("traffic_status") or None
    note = request.form.get("traffic_note") or None
    if not status and not note:
        return redirect(url_for("node_detail", node_id=node_id))

    ok = set_traffic_info(node_id, status=status, note=note)
    if not ok:
        flash("Không tìm thấy nút giao để cập nhật", "error")
    else:
        flash("Đã cập nhật tình trạng giao thông", "success")

    return redirect(url_for("node_detail", node_id=node_id))


@app.route("/node/<node_id>/settings", methods=["POST"])
@login_required
def update_node_settings(node_id):
    """Cập nhật cấu hình thông tin nút giao: tên nút, hướng đi.

    (Chế độ + chu kỳ đèn sẽ dùng form riêng để rõ ràng hơn.)
    """
    intersection_name = request.form.get("intersection_name") or None
    intersection_type = request.form.get("intersection_type") or None
    dir_n = request.form.get("dir_N") or None
    dir_s = request.form.get("dir_S") or None
    dir_e = request.form.get("dir_E") or None
    dir_w = request.form.get("dir_W") or None
    lat_val = request.form.get("lat")
    lon_val = request.form.get("lon")

    coords = None
    if lat_val is not None and lon_val is not None and str(lat_val).strip() and str(lon_val).strip():
        try:
            coords = {"lat": float(lat_val), "lon": float(lon_val)}
        except ValueError:
            flash("Tọa độ không hợp lệ", "error")
            return redirect(url_for("node_detail", node_id=node_id))

    # Cập nhật tên + tên hướng trên server
    dirs = {"N": dir_n, "S": dir_s, "E": dir_e, "W": dir_w}
    ok_cfg = set_node_settings(
        node_id,
        intersection_name=intersection_name,
        directions=dirs,
        intersection_type=intersection_type,
        coords=coords,
    )

    # Chuẩn bị payload cấu hình gửi ngược xuống client (nếu node đang online)
    settings_cmd = {"type": "settings"}
    has_settings = False
    if intersection_name and intersection_name.strip():
        settings_cmd["intersection_name"] = intersection_name.strip()
        has_settings = True

    if intersection_type and intersection_type.strip():
        settings_cmd["intersection_type"] = intersection_type.strip()
        has_settings = True

    dir_payload = {}
    for key, val in ("N", dir_n), ("S", dir_s), ("E", dir_e), ("W", dir_w):
        if val and str(val).strip():
            dir_payload[key] = str(val).strip()
    if dir_payload:
        settings_cmd["directions"] = dir_payload
        has_settings = True

    if coords:
        settings_cmd["coords"] = coords
        has_settings = True

    ok_push = True
    if has_settings:
        ok_push = send_command(node_id, settings_cmd)

    if not ok_cfg:
        flash("Không tìm thấy nút giao để cập nhật cấu hình", "error")
    else:
        bump_config_version(node_id)
        msg = "Đã lưu cấu hình thông tin nút giao"
        if not ok_push:
            msg += " (không gửi được cấu hình xuống client)"
        flash(msg, "success")

    return redirect(url_for("node_detail", node_id=node_id))


@app.route("/node/<node_id>/control", methods=["POST"])
@login_required
def update_node_control(node_id):
    """Cập nhật chế độ điều khiển và chu kỳ đèn cho nút giao."""
    mode = request.form.get("mode") or None
    ns_green = request.form.get("ns_green") or None
    ns_yellow = request.form.get("ns_yellow") or None
    ew_green = request.form.get("ew_green") or None
    ew_yellow = request.form.get("ew_yellow") or None

    cycle = {}
    for key, val in (
        ("ns_green", ns_green),
        ("ns_yellow", ns_yellow),
        ("ew_green", ew_green),
        ("ew_yellow", ew_yellow),
    ):
        if val:
            try:
                cycle[key] = int(val)
            except ValueError:
                flash("Giá trị chu kỳ phải là số giây", "error")
                return redirect(url_for("node_detail", node_id=node_id))

    ok_cycle = True
    if cycle:
        ok_cycle = set_cycle_settings(node_id, cycle=cycle)

    # Gửi cấu hình chu kỳ xuống client (nếu đang online)
    ok_push_cycle = True
    if cycle:
        cmd = {"type": "settings", "cycle": cycle}
        ok_push_cycle = send_command(node_id, cmd)

    # Nếu có chọn chế độ, gửi lệnh tới node
    ok_mode = True
    ok_mode_local = True
    if mode:
        ok_mode_local = set_node_mode(node_id, mode)
        ok_mode = send_command(node_id, {"type": "mode", "mode": mode.upper()})

    changed = (cycle and ok_cycle) or (mode and ok_mode_local)
    if changed:
        bump_config_version(node_id)

    if not ok_cycle and cycle:
        flash("Không tìm thấy nút giao để lưu chu kỳ", "error")
    else:
        msg = "Đã cập nhật chế độ / chu kỳ đèn"
        if not ok_push_cycle and cycle:
            msg += " (không gửi được chu kỳ xuống client)"
        if not ok_mode and mode:
            msg += " (không gửi được lệnh chế độ tới node)"
        flash(msg, "success")

    return redirect(url_for("node_detail", node_id=node_id))


@app.route("/node/<node_id>/pole_timing", methods=["POST"])
@login_required
def update_pole_timing(node_id):
    """Cập nhật chu kỳ theo từng trụ p1..p4."""
    poles = {}
    fields = ("sg", "sy", "sr", "lr1", "lg", "ly", "lr2", "leftEnabled")

    for idx in (1, 2, 3, 4):
        key = f"p{idx}"
        conf = {}
        for f in fields:
            raw = request.form.get(f"{key}_{f}")
            if raw is None or str(raw).strip() == "":
                continue
            try:
                val = int(raw)
                if val < 0:
                    raise ValueError()
                conf[f] = val
            except ValueError:
                flash(f"Giá trị {key}_{f} phải là số nguyên >= 0", "error")
                return redirect(url_for("node_detail", node_id=node_id))
        if conf:
            poles[key] = conf

    if not poles:
        flash("Chưa có dữ liệu chu kỳ theo trụ hợp lệ", "error")
        return redirect(url_for("node_detail", node_id=node_id))

    ok = set_pole_timing_settings(node_id, pole_timing=poles)
    ok_push = send_command(node_id, {"type": "settings", "pole_timing": poles})
    if ok:
        bump_config_version(node_id)

    if not ok:
        flash("Không tìm thấy nút giao để lưu chu kỳ theo trụ", "error")
    else:
        msg = "Đã lưu chu kỳ theo trụ"
        if not ok_push:
            msg += " (không gửi được cấu hình xuống client)"
        flash(msg, "success")

    return redirect(url_for("node_detail", node_id=node_id))


@app.route("/node/<node_id>/camera", methods=["POST"])
@login_required
def update_node_camera(node_id):
    """Cập nhật danh sách camera cho nút giao (nhiều luồng, có tên)."""
    names = request.form.getlist("cam_name")
    snaps = request.form.getlist("cam_snapshot")
    streams = request.form.getlist("cam_stream")

    cameras = []
    for name, snap, stream in zip(names, snaps, streams):
        name = (name or "").strip()
        snap = (snap or "").strip()
        stream = (stream or "").strip()
        # Bỏ dòng trống hoàn toàn
        if not (name or snap or stream):
            continue
        cameras.append({"name": name, "snapshot": snap, "stream": stream})

    if not cameras:
        # Không có dòng nào hợp lệ, chỉ cần quay lại mà không báo lỗi lớn
        flash("Chưa nhập thông tin camera hợp lệ", "error")
        return redirect(url_for("node_detail", node_id=node_id))

    ok_cam = set_camera_settings(node_id, camera=cameras)

    # Gửi cấu hình camera đầu tiên xuống client (tùy chọn, nếu client cần)
    ok_push_cam = True
    first = cameras[0]
    if first:
        cam_payload = {k: v for k, v in first.items() if k in ("snapshot", "stream") and v}
        cmd = {"type": "settings"}
        if cam_payload:
            cmd["camera"] = cam_payload
        # Đẩy luôn toàn bộ danh sách cameras xuống client để client lưu bền
        cmd["cameras"] = cameras
        ok_push_cam = send_command(node_id, cmd)

    if not ok_cam:
        flash("Không tìm thấy nút giao để lưu camera", "error")
    else:
        bump_config_version(node_id)
        msg = "Đã cập nhật danh sách camera"
        if not ok_push_cam:
            msg += " (không gửi được cấu hình xuống client)"
        flash(msg, "success")

    return redirect(url_for("node_detail", node_id=node_id))

if __name__ == "__main__":
    # Khởi tạo CSDL người dùng
    init_user_db()

    # Chạy socket server ở thread nền
    threading.Thread(target=server_loop, daemon=True).start()
    # Chạy web server - tắt debug/reloader để không tạo 2 process
    app.run(host="0.0.0.0", port=5001, debug=False, use_reloader=False)
