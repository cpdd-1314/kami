"""SQLite 数据库初始化与操作"""
import sqlite3
import secrets
import hashlib
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo


def _utc_now() -> datetime:
    """统一使用 UTC，避免不同部署时区让卡密相差几个小时"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _parse_dt(value: str) -> datetime:
    """兼容旧的无时区时间（按 UTC）和带时区时间"""
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def format_local(value, label: bool = False) -> str:
    """UTC 存储时间转北京时间显示"""
    if not value:
        return ""
    dt = _parse_dt(value) if isinstance(value, str) else value
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M") + ("（北京时间）" if label else "")

# 数据库文件路径：可通过环境变量 KAMI_DB_PATH 指定（便于 Zeabur 等平台挂载持久卷，如 /data/kami.db）
DB_PATH = os.environ.get("KAMI_DB_PATH") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "kami.db"
)
os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)

SAFE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 排除 0 O 1 I


def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    conn = get_conn()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS cards (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT UNIQUE NOT NULL,
            status TEXT NOT NULL DEFAULT 'unused',   -- unused / used
            duration_days INTEGER NOT NULL DEFAULT 0, -- 0 = 永久
            created_at TEXT NOT NULL,
            used_at TEXT,
            expire_at TEXT,
            used_by TEXT,
            site_domain TEXT,                          -- 绑定网站域名，NULL = 全网通用
            note TEXT
        );
        CREATE TABLE IF NOT EXISTS admins (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sites (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            domain TEXT UNIQUE NOT NULL,
            note TEXT,
            created_at TEXT NOT NULL
        );
        """
    )
    # 旧库升级：设备绑定字段
    for col, ddl in (
        ("device", "ALTER TABLE cards ADD COLUMN device TEXT"),
        ("multi_device", "ALTER TABLE cards ADD COLUMN multi_device INTEGER NOT NULL DEFAULT 0"),
        ("max_devices", "ALTER TABLE cards ADD COLUMN max_devices INTEGER NOT NULL DEFAULT 1"),
        ("devices", "ALTER TABLE cards ADD COLUMN devices TEXT"),
        ("duration_min", "ALTER TABLE cards ADD COLUMN duration_min INTEGER NOT NULL DEFAULT 0"),
        ("disabled", "ALTER TABLE cards ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0"),
    ):
        try:
            conn.execute(ddl)
        except Exception:
            pass
    # 默认管理员 admin / admin123
    if not conn.execute("SELECT 1 FROM admins LIMIT 1").fetchone():
        conn.execute(
            "INSERT INTO admins (username, password_hash) VALUES (?, ?)",
            ("admin", hash_password("admin123")),
        )
    conn.commit()
    conn.close()


def data_version() -> str:
    """数据版本号：卡密数/最大id/已用数 + 站点数/最大id，任一变化即代表数据有更新"""
    conn = get_conn()
    a = conn.execute(
        "SELECT COUNT(*), IFNULL(MAX(id),0), IFNULL(SUM(status='used'),0), IFNULL(SUM(disabled=1),0) FROM cards"
    ).fetchone()
    b = conn.execute("SELECT COUNT(*), IFNULL(MAX(id),0) FROM sites").fetchone()
    conn.close()
    return f"{a[0]}:{a[1]}:{a[2]}:{a[3]}:{b[0]}:{b[1]}"


def site_stats(domain: str) -> dict:
    """某个站点（含通用卡密）的数据概览"""
    conn = get_conn()
    now = _utc_now().isoformat(timespec="seconds")
    row = conn.execute(
        """SELECT COUNT(*) total,
                  IFNULL(SUM(status='unused'),0) unused,
                  IFNULL(SUM(status='used' AND (expire_at IS NULL OR expire_at > ?)),0) used,
                  IFNULL(SUM(status='used' AND expire_at IS NOT NULL AND expire_at <= ?),0) expired
           FROM cards WHERE site_domain IS NULL OR site_domain=?""",
        (now, now, domain),
    ).fetchone()
    conn.close()
    return {"total": row[0], "unused": row[1], "used": row[2], "expired": row[3]}


def hash_password(pwd: str) -> str:
    salt = secrets.token_hex(16)
    return salt + "$" + hashlib.sha256((salt + pwd).encode()).hexdigest()


def check_password(pwd: str, stored: str) -> bool:
    try:
        salt, _ = stored.split("$", 1)
    except ValueError:
        return False
    return hashlib.sha256((salt + pwd).encode()).hexdigest() == _


def generate_code() -> str:
    conn = get_conn()
    while True:
        parts = [
            "".join(secrets.choice(SAFE_CHARS) for _ in range(4)) for _ in range(4)
        ]
        code = "-".join(parts)
        if not conn.execute("SELECT 1 FROM cards WHERE code=?", (code,)).fetchone():
            conn.close()
            return code


def create_cards(count: int, duration_days: int, note: str = "", site_domain: str | None = None, max_devices: int = 1, duration_min: int = 0) -> list[str]:
    """生成卡密。duration_days=天；duration_min=额外的分钟数（小时/分钟卡用）"""
    conn = get_conn()
    codes = []
    now = _utc_now().isoformat(timespec="seconds")
    for _ in range(min(max(count, 1), 500)):
        code = generate_code()
        conn.execute(
            "INSERT INTO cards (code, status, duration_days, duration_min, created_at, site_domain, note, multi_device, max_devices) VALUES (?,?,?,?,?,?,?,?,?)",
            (code, "unused", duration_days, max(0, int(duration_min or 0)), now, site_domain, note,
             1 if not max_devices else 0, max(0, int(max_devices))),
        )
        codes.append(code)
    conn.commit()
    conn.close()
    try:
        import backup; backup.mark_dirty()
    except Exception:
        pass
    return codes


def create_custom_cards(raw_codes=None, duration_days: int = 0, note: str = "",
                        site_domain: str | None = None, max_devices: int = 1,
                        duration_min: int = 0):
    """按用户指定的卡密创建（如 123456、1a2a、iuahduh），大小写不敏感去重。
    返回 (created: list[str], skipped: list[str])"""
    conn = get_conn()
    created, skipped = [], []
    now = _utc_now().isoformat(timespec="seconds")
    for raw in (raw_codes or []):
        code = (raw or "").strip()
        if not code or len(code) > 64:
            continue
        dup = conn.execute(
            "SELECT 1 FROM cards WHERE code = ? COLLATE NOCASE", (code,)
        ).fetchone()
        if dup:
            skipped.append(code)
            continue
        conn.execute(
            "INSERT INTO cards (code, status, duration_days, duration_min, created_at, site_domain, note, multi_device, max_devices) VALUES (?,?,?,?,?,?,?,?,?)",
            (code, "unused", max(0, int(duration_days or 0)), max(0, int(duration_min or 0)), now,
             site_domain, note, 1 if not max_devices else 0, max(0, int(max_devices))),
        )
        created.append(code)
    conn.commit()
    conn.close()
    if created:
        try:
            import backup; backup.mark_dirty()
        except Exception:
            pass
    return created, skipped


def card_duration_min(row) -> int:
    """卡密总有效分钟数（0 = 永久）"""
    days = row["duration_days"] if "duration_days" in row.keys() else 0
    mins = row["duration_min"] if "duration_min" in row.keys() else 0
    return int(days or 0) * 1440 + int(mins or 0)


def duration_text(days: int, mins: int = 0) -> str:
    """有效期的人类可读文案"""
    total = int(days or 0) * 1440 + int(mins or 0)
    if total <= 0:
        return "永久"
    d, rest = divmod(total, 1440)
    h, m = divmod(rest, 60)
    parts = []
    if d:
        parts.append(f"{d} 天")
    if h:
        parts.append(f"{h} 小时")
    if m:
        parts.append(f"{m} 分钟")
    return "".join(parts)


def extend_card(card_id: int, days: int = 0, hours: int = 0, minutes: int = 0):
    """给卡密续期/延长时间。返回 (ok, message)

    - 未使用卡密：直接累加有效期
    - 已使用且有到期时间：到期时间往后加
    - 永久卡密：已经是永久，无需续期
    """
    total = int(days or 0) * 1440 + int(hours or 0) * 60 + int(minutes or 0)
    if total <= 0:
        return False, "请填写要延长的时间"
    conn = get_conn()
    row = conn.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
    if not row:
        conn.close()
        return False, "卡密不存在"
    if row["status"] == "unused":
        if card_duration_min(row) <= 0:
            conn.close()
            return False, "该卡密是永久卡，无需续期"
        mins = int(row["duration_min"] or 0) + total
        conn.execute("UPDATE cards SET duration_min=? WHERE id=?", (mins, card_id))
        conn.commit()
        conn.close()
        try:
            import backup; backup.mark_dirty()
        except Exception:
            pass
        return True, f"已延长 {duration_text(0, total)}，现在有效期：{duration_text(row['duration_days'], mins)}"
    # 已使用：续期从「当前操作时间」算起，而不是从旧的到期时间叠加。
    # 这样即使卡密已经过期，续期后也是从现在重新开始计算，不会一续期还是过期。
    now = _utc_now()
    new_exp = now + timedelta(minutes=total)
    conn.execute("UPDATE cards SET expire_at=? WHERE id=?", (new_exp.isoformat(timespec="seconds"), card_id))
    conn.commit()
    conn.close()
    try:
        import backup; backup.mark_dirty()
    except Exception:
        pass
    return True, f"已从当前时间续期 {duration_text(0, total)}，新到期时间：{format_local(new_exp.isoformat(timespec='seconds'), True)}"

def _fp(device: str) -> str:
    """取设备标识中的硬件指纹部分"""
    return device.partition("#")[2] if device else ""


def _dev_list(row) -> list[str]:
    """已绑定的设备列表（兼容旧数据：只有 device 单设备）"""
    raw = row["devices"] if "devices" in row.keys() else None
    lst = [x for x in (raw or "").split("||") if x]
    old = row["device"] if "device" in row.keys() else None
    if old and old not in lst:
        lst.append(old)
    return lst


def _is_disabled(row) -> bool:
    try:
        return bool(row["disabled"])
    except (IndexError, KeyError):
        return False


def set_disabled(card_id: int, disabled: bool):
    """停用 / 启用卡密（停用后下次心跳校验立即失败 → 客户端锁屏）"""
    conn = get_conn()
    if not conn.execute("SELECT id FROM cards WHERE id=?", (card_id,)).fetchone():
        conn.close()
        return False, "卡密不存在"
    conn.execute("UPDATE cards SET disabled=? WHERE id=?", (1 if disabled else 0, card_id))
    conn.commit()
    conn.close()
    try:
        import backup; backup.mark_dirty()
    except Exception:
        pass
    return True, "已停用" if disabled else "已启用"


def _device_ok(row, device: str):
    """设备限制校验（仅用于「复核」，不新增设备）。返回 None 通过，否则错误元组

    规则（按 max_devices）：
      - max_devices=0 → 不限设备
      - max_devices≥1 → 只能在已绑定设备上使用，最多绑定这么多台
      - 指纹（# 后半段）一致视为同一台机器（清缓存换盐也放行）
    """
    try:
        limit = row["max_devices"]
    except (IndexError, KeyError):
        limit = 0 if row["multi_device"] else 1
    if not limit:
        return None
    if not device:
        # 未提供设备号：说明是老版本客户端（没传 X-Kami-Device）
        # 不拦截，否则升级前的 App 全部无法使用；但也不新增绑定
        return None
    devs = _dev_list(row)
    if not devs:
        return None                      # 尚未绑定，首次激活
    fp = _fp(device)
    for d in devs:
        if d == device:
            return None
        if fp and _fp(d) == fp:
            return None                  # 同机换盐 → 放行
    if len(devs) < limit:
        return None                      # 还有空位（激活流程会把它加入设备池）
    return False, f"此卡密已在其他设备使用，本设备无法验证。如需在本设备使用，请购买新的卡密", None, "device"


def check_card(code: str, domain: str | None = None, device: str = ""):
    """回访校验（不激活、不扣次数）。返回 (ok, message, expire_at, key)"""
    code = (code or "").strip()
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM cards WHERE code = ? COLLATE NOCASE", (code,)).fetchone()
    except Exception:
        conn.close()
        raise
    if not row:
        conn.close()
        return False, "卡密无效", None, "invalid"
    if _is_disabled(row):
        conn.close()
        return False, "卡密已被停用", None, "disabled"
    if row["site_domain"] and domain and row["site_domain"] != domain:
        conn.close()
        return False, f"该卡密仅限 {row['site_domain']} 使用", None, "limit"
    if row["status"] == "used":
        bad = _device_ok(row, device)
        if bad:
            conn.close()
            return bad
        # 新设备且还有空位 → 追加绑定（多设备卡密）
        try:
            limit = row["max_devices"]
        except (IndexError, KeyError):
            limit = 0 if row["multi_device"] else 1
        devs = _dev_list(row)
        if limit and device and device not in devs and len(devs) < limit:
            devs.append(device)
            conn.execute("UPDATE cards SET devices=?, device=COALESCE(device,?) WHERE id=?",
                         ("||".join(devs), device, row["id"]))
            conn.commit()
        conn.close()
        exp = row["expire_at"]
        if not exp:
            return True, "永久有效", None, "ok"
        try:
            if _parse_dt(exp) > _utc_now():
                return True, "卡密有效", exp, "ok"
        except ValueError:
            pass
        return False, "卡密已过期", None, "expired"
    conn.close()
    return False, "卡密未激活", None, "notyet"


def verify_card(code: str, user: str = "", domain: str | None = None, device: str = ""):
    code = (code or "").strip()
    conn = get_conn()
    row = conn.execute("SELECT * FROM cards WHERE code = ? COLLATE NOCASE", (code,)).fetchone()
    if not row:
        conn.close()
        return False, "卡密无效", None, "invalid"
    if _is_disabled(row):
        conn.close()
        return False, "卡密已被停用", None, "disabled"
    # 站点绑定检查
    if row["site_domain"] and domain and row["site_domain"] != domain:
        conn.close()
        return False, f"该卡密仅限 {row['site_domain']} 使用", None, "limit"
    now = _utc_now()
    if row["status"] == "used":
        bad = _device_ok(row, device)
        if bad:
            conn.close()
            return bad
        # 有效期判断（注意：永久卡密 expire_at 为空）
        exp = row["expire_at"]
        if exp:
            try:
                if _parse_dt(exp) <= now:
                    conn.close()
                    return False, "卡密已过期", None, "expired"
            except ValueError:
                pass
        # 新设备且还有空位 → 追加绑定（多设备卡密）
        try:
            limit = row["max_devices"]
        except (IndexError, KeyError):
            limit = 0 if row["multi_device"] else 1
        devs = _dev_list(row)
        if limit and device and device not in devs and len(devs) < limit:
            devs.append(device)
            conn.execute("UPDATE cards SET devices=?, device=COALESCE(device,?) WHERE id=?",
                         ("||".join(devs), device, row["id"]))
            conn.commit()
        conn.close()
        if exp:
            return True, "卡密有效", exp, "ok"
        return True, "永久有效", None, "ok"
    # 激活（有效期 = 天 + 小时/分钟，统一按分钟算）
    total_min = card_duration_min(row)
    expire_at = (
        (now + timedelta(minutes=total_min)).isoformat(timespec="seconds")
        if total_min > 0
        else None
    )
    # 绑定设备到设备池（受 max_devices 限制）
    devs = _dev_list(row)
    if device and device not in devs:
        try:
            limit = row["max_devices"]
        except (IndexError, KeyError):
            limit = 0 if row["multi_device"] else 1
        if limit and len(devs) >= limit:
            conn.close()
            return False, f"此卡密已在其他设备使用，本设备无法验证。如需在本设备使用，请购买新的卡密", None, "device"
        devs.append(device)
    conn.execute(
        "UPDATE cards SET status='used', used_at=?, expire_at=?, used_by=?, site_domain=COALESCE(?, site_domain), device=COALESCE(?, device), devices=? WHERE id=?",
        (now.isoformat(timespec="seconds"), expire_at, user, domain,
         (device or user or None), "||".join(devs), row["id"]),
    )
    # 登记接入网站
    if domain:
        conn.execute(
            "INSERT OR IGNORE INTO sites (domain, created_at) VALUES (?, ?)",
            (domain, now.isoformat(timespec="seconds")),
        )
    conn.commit()
    conn.close()
    return True, "验证成功", expire_at, "ok"

    try:
        import backup; backup.mark_dirty()
    except Exception:
        pass

def list_cards(status: str | None = None, q: str | None = None, domain: str | None = None):
    conn = get_conn()
    sql = "SELECT * FROM cards WHERE 1=1"
    params: list = []
    if status in ("unused", "used", "disabled"):
        if status == "disabled":
            sql += " AND disabled=1"
        else:
            sql += " AND status=?"
            params.append(status)
    if domain == "__none__":
        sql += " AND (site_domain IS NULL OR site_domain='')"
    elif domain:
        sql += " AND site_domain=?"
        params.append(domain)
    if q:
        sql += " AND (code LIKE ? OR IFNULL(note,'') LIKE ? OR IFNULL(used_by,'') LIKE ?)"
        params += [f"%{q}%"] * 3
    sql += " ORDER BY id DESC LIMIT 1000"
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    conn.close()
    # 动态过期
    now = _utc_now()
    for r in rows:
        r["is_disabled"] = bool(r.get("disabled") or 0)
        r["is_expired"] = bool(
            r["expire_at"] and r["status"] == "used"
            and _expired(r["expire_at"], now)
        )
        # 设备信息可读化
        try:
            limit = r["max_devices"]
        except KeyError:
            limit = 0 if r["multi_device"] else 1
        cnt = len(_dev_list(r))
        if not limit:
            r["device_text"] = "不限设备"
        elif cnt == 0:
            r["device_text"] = f"未绑定（限 {limit} 台）"
        else:
            r["device_text"] = f"{cnt}/{limit} 台"
    return rows


def _expired(exp: str, now) -> bool:
    try:
        return _parse_dt(exp) <= now
    except ValueError:
        return False


def stats():
    rows = list_cards()
    total = len(rows)
    unused = sum(1 for r in rows if r["status"] == "unused")
    used = sum(1 for r in rows if r["status"] == "used" and not r["is_expired"])
    expired = sum(1 for r in rows if r["status"] == "used" and r["is_expired"])
    return {"total": total, "unused": unused, "used": used, "expired": expired}


def delete_card(card_id: int):
    conn = get_conn()
    conn.execute("DELETE FROM cards WHERE id=?", (card_id,))
    conn.commit()
    conn.close()
    try:
        import backup; backup.mark_dirty()
    except Exception:
        pass


def change_password(username: str, old_pwd: str, new_pwd: str) -> tuple[bool, str]:
    """修改管理员密码。返回 (是否成功, 提示信息)"""
    conn = get_conn()
    row = conn.execute("SELECT * FROM admins WHERE username=?", (username,)).fetchone()
    if not row or not check_password(old_pwd, row["password_hash"]):
        conn.close()
        return False, "原密码错误"
    if len(new_pwd) < 6:
        conn.close()
        return False, "新密码至少 6 位"
    conn.execute(
        "UPDATE admins SET password_hash=? WHERE username=?",
        (hash_password(new_pwd), username),
    )
    conn.commit()
    conn.close()
    try:
        import backup; backup.mark_dirty()
    except Exception:
        pass
    return True, "密码修改成功，请重新登录"


THEME_DEFAULT = {"title": "请输入卡密", "sub": "验证通过后即可查看本页内容", "btn": "验 证", "color": "#6366f1"}

# 解锁方式：blur 模糊 / dim 变暗 / lock 锁屏
UNLOCK_MODES = {"blur": "锁屏模糊", "dim": "深色变暗", "lock": "完全隐藏"}
DEFAULT_MODE = "blur"


def _ensure_site_columns(conn):
    """站点扩展列（解锁方式、接入语言、作者面板 token / 自定义后缀）"""
    for col, typ in (
        ("unlock_mode", "TEXT"),
        ("lang", "TEXT"),
        ("token", "TEXT"),
        ("panel_slug", "TEXT"),
    ):
        try:
            conn.execute(f"ALTER TABLE sites ADD COLUMN {col} {typ}")
        except Exception:
            pass  # 列已存在


def site_settings(domain: str | None) -> dict:
    """读取网站设置：解锁方式 + 语言（未设置为空=自动检测）"""
    s = {"unlock_mode": DEFAULT_MODE, "lang": ""}
    if not domain:
        return s
    conn = get_conn()
    _ensure_site_columns(conn)
    row = conn.execute("SELECT unlock_mode, lang FROM sites WHERE domain=?", (domain,)).fetchone()
    conn.close()
    if row:
        if row["unlock_mode"] in UNLOCK_MODES:
            s["unlock_mode"] = row["unlock_mode"]
        if row["lang"]:
            s["lang"] = row["lang"]
    return s


def set_site_unlock_mode(site_id: int, mode: str):
    if mode not in UNLOCK_MODES:
        return False
    conn = get_conn()
    _ensure_site_columns(conn)
    conn.execute("UPDATE sites SET unlock_mode=? WHERE id=?", (mode, site_id))
    conn.commit()
    conn.close()
    try:
        import backup; backup.mark_dirty()
    except Exception:
        pass
    return True


def set_site_lang(site_id: int, lang: str):
    """lang 为空字符串表示自动检测"""
    conn = get_conn()
    _ensure_site_columns(conn)
    conn.execute("UPDATE sites SET lang=? WHERE id=?", ((lang or "").strip() or None, site_id))
    conn.commit()
    conn.close()
    try:
        import backup; backup.mark_dirty()
    except Exception:
        pass
    return True


def _ensure_token_column(conn):
    _ensure_site_columns(conn)


def site_token(site_id: int) -> tuple[str, str] | None:
    """获取（必要时生成）网站指定链接 token。返回 (domain, token)"""
    conn = get_conn()
    _ensure_token_column(conn)
    row = conn.execute("SELECT domain, token FROM sites WHERE id=?", (site_id,)).fetchone()
    if not row:
        conn.close()
        return None
    tok = row["token"] or secrets.token_urlsafe(16)
    if not row["token"]:
        conn.execute("UPDATE sites SET token=? WHERE id=?", (tok, site_id))
        conn.commit()
    try:
        import backup; backup.mark_dirty()
    except Exception:
        pass
    conn.close()
    return row["domain"], tok


def site_by_token(token: str):
    """按面板 token 或自定义后缀查找站点域名"""
    conn = get_conn()
    _ensure_token_column(conn)
    row = conn.execute(
        "SELECT domain FROM sites WHERE token=? OR IFNULL(panel_slug,'')=?", (token, token)
    ).fetchone()
    conn.close()
    return row["domain"] if row else None


def set_panel_slug(site_id: int, slug: str) -> tuple[bool, str]:
    """设置作者面板自定义后缀。返回 (ok, message)"""
    conn = get_conn()
    _ensure_token_column(conn)
    if conn.execute("SELECT 1 FROM sites WHERE IFNULL(panel_slug,'')=? AND id!=?", (slug, site_id)).fetchone():
        conn.close()
        return False, f"后缀「{slug}」已被其他网站使用"
    conn.execute("UPDATE sites SET panel_slug=? WHERE id=?", (slug, site_id))
    conn.commit()
    conn.close()
    return True, "ok"


def list_sites():
    conn = get_conn()
    _ensure_site_columns(conn)
    rows = [dict(r) for r in conn.execute("SELECT * FROM sites ORDER BY id DESC").fetchall()]
    conn.close()
    for s in rows:
        if s.get("unlock_mode") not in UNLOCK_MODES:
            s["unlock_mode"] = DEFAULT_MODE
        s["lang"] = s.get("lang") or ""
    # 每个网站的卡密统计（含全网通用卡密在其上的激活数）
    now = _utc_now()
    for s in rows:
        conn = get_conn()
        s["bound_total"] = conn.execute(
            "SELECT COUNT(*) FROM cards WHERE site_domain=?", (s["domain"],)
        ).fetchone()[0]
        s["bound_unused"] = conn.execute(
            "SELECT COUNT(*) FROM cards WHERE site_domain=? AND status='unused'", (s["domain"],)
        ).fetchone()[0]
        s["activated"] = conn.execute(
            "SELECT COUNT(*) FROM cards WHERE status='used' AND (site_domain=? OR site_domain IS NULL) AND used_by IS NOT NULL",
            (s["domain"],),
        ).fetchone()[0]
        last = conn.execute(
            "SELECT MAX(used_at) FROM cards WHERE status='used' AND (site_domain=? OR site_domain IS NULL)",
            (s["domain"],),
        ).fetchone()[0]
        s["last_active"] = last
        s["is_expired_active"] = bool(
            last and any(
                r["expire_at"] and _parse_dt(r["expire_at"]) <= now
                for r in conn.execute(
                    "SELECT expire_at FROM cards WHERE status='used' AND site_domain=?", (s["domain"],)
                ).fetchall()
            )
        ) if s["domain"] else False
        conn.close()
    return rows


def delete_site(site_id: int):
    conn = get_conn()
    conn.execute("DELETE FROM sites WHERE id=?", (site_id,))
    conn.commit()
    conn.close()
    try:
        import backup; backup.mark_dirty()
    except Exception:
        pass


APP_ID_RE = __import__("re").compile(r"^[a-z0-9][a-z0-9._-]{1,62}$")


def normalize_domain(raw: str) -> str:
    """把用户填的各种写法统一成标识：https://a.com/x -> a.com；App 英文标识原样保留"""
    d = (raw or "").strip().lower()
    if not d:
        return ""
    if "//" in d:
        d = d.split("//", 1)[1]
    d = d.split("/", 1)[0]
    if "@" in d:
        d = d.split("@", 1)[-1]
    if ":" in d:
        d = d.split(":", 1)[0]
    if d.startswith("www.") and d.count(".") >= 2:
        d = d[4:]
    return d


def site_exists(domain: str) -> bool:
    conn = get_conn()
    _ensure_site_columns(conn)
    row = conn.execute("SELECT 1 FROM sites WHERE domain=?", (normalize_domain(domain),)).fetchone()
    conn.close()
    return bool(row)


def is_app_id(raw: str) -> bool:
    """是否为 App 标识（没有点的英文名，如 myapp / myapp-pro）"""
    d = normalize_domain(raw)
    return bool(d) and "." not in d and bool(APP_ID_RE.match(d))


def add_site(raw_domain: str, note: str = "", unlock_mode: str | None = None, lang: str = "") -> tuple[bool, str, dict | None]:
    """手动新增接入网站或 App。返回 (是否成功, 提示, 网站信息 dict)"""
    domain = normalize_domain(raw_domain)
    if not domain:
        return False, "请填写网站域名或 App 标识", None
    if "." in domain:
        if not APP_ID_RE.match(domain) or len(domain) < 4:
            return False, "域名格式不正确，例如 example.com", None
    elif not APP_ID_RE.match(domain):
        return False, "格式不正确：网站填 example.com，App 填英文标识（如 myapp）", None
    conn = get_conn()
    _ensure_site_columns(conn)
    if conn.execute("SELECT 1 FROM sites WHERE domain=?", (domain,)).fetchone():
        conn.close()
        return False, "该网站已存在", None
    mode = unlock_mode if unlock_mode in UNLOCK_MODES else DEFAULT_MODE
    conn.execute(
        "INSERT INTO sites (domain, note, created_at, unlock_mode, lang) VALUES (?,?,?,?,?)",
        (
            domain,
            (note or "").strip() or None,
            _utc_now().isoformat(timespec="seconds"),
            mode,
            (lang or "").strip() or None,
        ),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM sites WHERE domain=?", (domain,)).fetchone()
    conn.close()
    try:
        import backup; backup.mark_dirty()
    except Exception:
        pass
    return True, "添加成功", dict(row) if row else None


# ---------------------------------------------------------------------------
# 卡密设备管理：生成后可随时调整设备上限、查看/解绑已绑定设备
# ---------------------------------------------------------------------------
def set_max_devices(card_id: int, max_devices: int):
    """调整单张卡密的设备上限。0 = 不限设备。

    注意：调小不会自动解绑已超出的设备，但再次校验时超出的设备会被拒绝，
    管理员可用 unbind_device 手动解绑。
    """
    conn = get_conn()
    if not conn.execute("SELECT 1 FROM cards WHERE id=?", (card_id,)).fetchone():
        conn.close()
        return False, "卡密不存在"
    conn.execute(
        "UPDATE cards SET max_devices=?, multi_device=? WHERE id=?",
        (max(0, int(max_devices)), 1 if max_devices else 0, card_id),
    )
    conn.commit()
    conn.close()
    try:
        import backup; backup.mark_dirty()
    except Exception:
        pass
    return True, "设备上限已更新"


def add_card_device(card_id: int, device: str):
    """后台手动给卡密添加一台设备；已满时自动把设备上限 +1"""
    device = (device or "").strip()
    if not device:
        return False, "请填写设备标识"
    conn = get_conn()
    row = conn.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
    if not row:
        conn.close()
        return False, "卡密不存在"
    if row["disabled"]:
        conn.close()
        return False, "卡密已停用，请先启用"
    devs = _dev_list(row)
    if device in devs:
        conn.close()
        return False, "该设备已经绑定过了"
    limit = int(row["max_devices"] or 0)
    if limit and len(devs) >= limit:
        limit = len(devs) + 1
    devs.append(device)
    conn.execute(
        "UPDATE cards SET devices=?, device=COALESCE(device,?), max_devices=?, multi_device=? WHERE id=?",
        ("||".join(devs), device, limit, 1 if limit else 0, card_id),
    )
    conn.commit()
    conn.close()
    try:
        import backup; backup.mark_dirty()
    except Exception:
        pass
    text = "不限设备" if limit == 0 else f"{len(devs)}/{limit} 台"
    return True, f"设备已添加，当前 {text}"


def unbind_device(card_id: int, device: str):
    """解绑卡密的一台设备；device 传 '__all__' 清空全部。"""
    conn = get_conn()
    row = conn.execute("SELECT devices, device FROM cards WHERE id=?", (card_id,)).fetchone()
    if not row:
        conn.close()
        return False, "卡密不存在"
    devs = _dev_list(row)
    if device == "__all__":
        remain = []
    else:
        remain = [d for d in devs if d != device]
    conn.execute(
        "UPDATE cards SET devices=?, device=? WHERE id=?",
        ("||".join(remain), remain[0] if remain else None, card_id),
    )
    conn.commit()
    conn.close()
    try:
        import backup; backup.mark_dirty()
    except Exception:
        pass
    return True, f"已解绑，剩余 {len(remain)} 台设备"
