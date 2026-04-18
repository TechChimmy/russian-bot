from flask import Flask, render_template, request, redirect, url_for, session, flash, Response
from functools import wraps
from datetime import datetime, timedelta
import csv, io, os
from urllib.request import urlopen
from urllib.error import URLError

app = Flask(__name__)
app.secret_key = os.getenv("ADMIN_PANEL_SECRET", "change_this_secret")
app.jinja_env.globals['enumerate'] = enumerate
app.jinja_env.filters['enumerate'] = enumerate

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "invest_bot.db")

def get_db():
    import sqlite3
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "admin_id" not in session:
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated

def full_admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "admin_id" not in session:
            return redirect(url_for("login"))
        if session.get("admin_role") != "admin":
            flash("Недостаточно прав доступа", "error")
            return redirect(url_for("dashboard"))
        return f(*args, **kwargs)
    return decorated

@app.route("/photo/<path:file_id>")
@admin_required
def telegram_photo(file_id):
    """Прокси для показа фото чеков из Telegram."""
    import json
    token = os.getenv("BOT_TOKEN", "")
    try:
        with urlopen(f"https://api.telegram.org/bot{token}/getFile?file_id={file_id}", timeout=10) as r:
            data = json.loads(r.read())
        if not data.get("ok"):
            return Response("Фото не найдено", status=404)
        file_path = data["result"]["file_path"]
        with urlopen(f"https://api.telegram.org/file/bot{token}/{file_path}", timeout=15) as img:
            content = img.read()
        content_type = "image/png" if file_path.endswith(".png") else "image/jpeg"
        return Response(content, content_type=content_type)
    except Exception as e:
        return Response(f"Ошибка: {e}", status=500)


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        telegram_id = request.form.get("telegram_id", "").strip()
        password = request.form.get("password", "").strip()
        if password != os.getenv("ADMIN_PASSWORD", "admin123"):
            flash("Неверный пароль", "error")
            return render_template("login.html")
        db = get_db()
        admin = db.execute("SELECT * FROM admins WHERE telegram_id=?", (telegram_id,)).fetchone()
        db.close()
        if not admin:
            flash("Администратор не найден", "error")
            return render_template("login.html")
        session["admin_id"] = admin["id"]
        session["admin_telegram_id"] = admin["telegram_id"]
        session["admin_name"] = admin["name"]
        session["admin_role"] = admin["role"]
        return redirect(url_for("dashboard"))
    return render_template("login.html")

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

@app.route("/")
@admin_required
def dashboard():
    db = get_db()
    s = {}
    s["total_users"] = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    s["new_today"] = db.execute("SELECT COUNT(*) FROM users WHERE DATE(registered_at)=DATE('now')").fetchone()[0]
    s["new_week"] = db.execute("SELECT COUNT(*) FROM users WHERE registered_at>=datetime('now','-7 days')").fetchone()[0]
    s["active_deposits"] = db.execute("SELECT COUNT(*) FROM deposits WHERE status='confirmed'").fetchone()[0]
    s["active_amount"] = db.execute("SELECT COALESCE(SUM(amount),0) FROM deposits WHERE status='confirmed'").fetchone()[0]
    s["total_invested"] = db.execute("SELECT COALESCE(SUM(amount),0) FROM deposits WHERE status IN ('confirmed','paid')").fetchone()[0]
    s["total_paid"] = db.execute("SELECT COALESCE(SUM(payout_amount),0) FROM deposits WHERE status='paid'").fetchone()[0]
    s["pending_payout"] = db.execute("SELECT COALESCE(SUM(payout_amount),0) FROM deposits WHERE status='confirmed'").fetchone()[0]
    s["pending_checks"] = db.execute("SELECT COUNT(*) FROM deposits WHERE status='pending'").fetchone()[0]
    db.close()
    return render_template("dashboard.html", stats=s)

def send_tg_message(telegram_id: int, text: str):
    """Отправляет сообщение пользователю через Telegram Bot API и сохраняет в историю."""
    import json, threading
    token = os.getenv("BOT_TOKEN", "")
    if not token:
        return

    def _send():
        try:
            payload = json.dumps({"chat_id": telegram_id, "text": text, "parse_mode": "HTML"}).encode()
            from urllib.request import Request
            req = Request(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST"
            )
            with urlopen(req, timeout=10):
                pass
        except Exception as e:
            app.logger.error(f"Telegram notify error: {e}")

    threading.Thread(target=_send, daemon=True).start()


def save_bot_message_to_history(db, user_id: int, text: str):
    """Сохраняет сообщение бота в историю чата чтобы ИИ знал контекст."""
    try:
        db.execute(
            "INSERT INTO chat_messages(user_id, sender, text, created_at) VALUES(?,?,?,datetime('now'))",
            (user_id, "bot", text)
        )
        db.commit()
    except Exception as e:
        app.logger.error(f"save_bot_message_to_history failed: {e}")


@app.route("/deposits")
@admin_required
def deposits():
    db = get_db()
    sf = request.args.get("status", "pending")
    deps = db.execute("""SELECT d.*,u.full_name,u.username,u.telegram_id,t.name as tariff_name
        FROM deposits d JOIN users u ON d.user_id=u.id JOIN tariffs t ON d.tariff_id=t.id
        WHERE d.status=? ORDER BY d.created_at DESC""", (sf,)).fetchall()
    db.close()
    return render_template("deposits.html", deposits=deps, status_filter=sf)

@app.route("/deposits/approve/<int:deposit_id>", methods=["POST"])
@admin_required
def approve_deposit(deposit_id):
    ca = request.form.get("custom_amount", "").strip()
    db = get_db()
    dep = db.execute("SELECT d.*, u.telegram_id FROM deposits d JOIN users u ON d.user_id=u.id WHERE d.id=?", (deposit_id,)).fetchone()
    if not dep:
        flash("Не найден", "error")
        return redirect(url_for("deposits"))
    tar = db.execute("SELECT * FROM tariffs WHERE id=?", (dep["tariff_id"],)).fetchone()
    payout_date = datetime.utcnow() + timedelta(days=tar["duration_days"])
    pd_str = payout_date.isoformat()
    amt = float(ca) if ca else dep["amount"]
    pa = round(amt * (1 + tar["profit_percent"] / 100))
    db.execute("UPDATE deposits SET status='confirmed',amount=?,payout_amount=?,confirmed_at=datetime('now'),payout_date=? WHERE id=?", (amt, pa, pd_str, deposit_id))
    db.execute("INSERT INTO admin_logs(admin_id,action,target_user_id,created_at) VALUES(?,?,?,datetime('now'))", (session["admin_id"], f"Одобрил #{deposit_id}", dep["user_id"]))
    db.commit()

    notify_text = (
        f"✅ <b>Твой вклад подтверждён!</b>\n\n"
        f"💰 Сумма: <b>{int(amt)} сом</b>\n"
        f"📈 Тариф: {tar['name']}\n"
        f"💵 К выплате: <b>{int(pa)} сом</b>\n"
        f"📅 Дата выплаты: {payout_date.strftime('%d.%m.%Y')}\n\n"
        f"Жди выплаты в указанный срок 🙂"
    )
    user_tg = dep["telegram_id"]
    save_bot_message_to_history(db, dep["user_id"], f"[вклад #{deposit_id} подтверждён, выплата {int(pa)} сом {payout_date.strftime('%d.%m.%Y')}]")
    db.close()
    send_tg_message(user_tg, notify_text)
    flash(f"✅ Депозит #{deposit_id} одобрен", "success")
    return redirect(url_for("deposits"))


@app.route("/deposits/reject/<int:deposit_id>", methods=["POST"])
@admin_required
def reject_deposit(deposit_id):
    comment = request.form.get("comment", "")
    db = get_db()
    dep = db.execute("SELECT d.*, u.telegram_id FROM deposits d JOIN users u ON d.user_id=u.id WHERE d.id=?", (deposit_id,)).fetchone()
    if not dep:
        flash("Не найден", "error")
        return redirect(url_for("deposits"))
    db.execute("UPDATE deposits SET status='rejected',admin_comment=? WHERE id=?", (comment, deposit_id))
    db.execute("INSERT INTO admin_logs(admin_id,action,target_user_id,created_at) VALUES(?,?,?,datetime('now'))", (session["admin_id"], f"Отклонил #{deposit_id}: {comment}", dep["user_id"]))
    db.commit()

    notify_text = (
        f"❌ <b>Чек не прошёл проверку</b>\n\n"
        + (f"Причина: {comment}\n\n" if comment else "")
        + f"Если есть вопросы — пиши, разберёмся 🙂"
    )
    user_tg = dep["telegram_id"]
    save_bot_message_to_history(db, dep["user_id"], f"[вклад #{deposit_id} отклонён. Причина: {comment or 'не указана'}]")
    db.close()
    send_tg_message(user_tg, notify_text)
    flash(f"❌ Депозит #{deposit_id} отклонён", "success")
    return redirect(url_for("deposits"))


@app.route("/deposits/paid/<int:deposit_id>", methods=["POST"])
@admin_required
def mark_paid(deposit_id):
    db = get_db()
    dep = db.execute("SELECT d.*, u.telegram_id FROM deposits d JOIN users u ON d.user_id=u.id WHERE d.id=?", (deposit_id,)).fetchone()
    if not dep:
        flash("Не найден", "error")
        return redirect(url_for("deposits", status="confirmed"))
    db.execute("UPDATE deposits SET status='paid',paid_at=datetime('now') WHERE id=?", (deposit_id,))
    db.execute("INSERT INTO admin_logs(admin_id,action,target_user_id,created_at) VALUES(?,?,?,datetime('now'))", (session["admin_id"], f"Выплата #{deposit_id}", dep["user_id"]))
    db.commit()

    notify_text = (
        f"💸 <b>Выплата отправлена!</b>\n\n"
        f"Сумма <b>{int(dep['payout_amount'] or dep['amount'])} сом</b> отправлена на {dep['payout_bank'] or ''} {dep['payout_phone'] or ''}.\n\n"
        f"Спасибо что доверяешь нам 🙏 Если хочешь снова — пиши!"
    )
    user_tg = dep["telegram_id"]
    save_bot_message_to_history(db, dep["user_id"], f"[выплата по вкладу #{deposit_id} отправлена — {int(dep['payout_amount'] or dep['amount'])} сом на {dep['payout_bank']} {dep['payout_phone']}]")
    db.close()
    send_tg_message(user_tg, notify_text)
    flash(f"💸 Выплата отмечена", "success")
    return redirect(url_for("deposits", status="confirmed"))

@app.route("/users")
@admin_required
def users():
    db = get_db()
    search = request.args.get("search", "")
    q = """SELECT u.*,(SELECT COUNT(*) FROM deposits WHERE user_id=u.id AND status='confirmed') as active_deps,
         (SELECT COUNT(*) FROM users r WHERE r.referrer_id=u.id) as refs_count
         FROM users u WHERE 1=1"""
    p = []
    if search:
        q += " AND (u.full_name LIKE ? OR u.username LIKE ? OR CAST(u.telegram_id AS TEXT) LIKE ?)"
        p.extend([f"%{search}%"] * 3)
    q += " ORDER BY u.registered_at DESC LIMIT 100"
    us = db.execute(q, p).fetchall()
    db.close()
    return render_template("users.html", users=us, search=search)

@app.route("/users/<int:user_id>")
@admin_required
def user_detail(user_id):
    db = get_db()
    user = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not user:
        flash("Не найден", "error")
        return redirect(url_for("users"))
    msgs = db.execute("SELECT * FROM chat_messages WHERE user_id=? ORDER BY created_at DESC LIMIT 100", (user_id,)).fetchall()
    deps = db.execute("SELECT d.*,t.name as tariff_name FROM deposits d JOIN tariffs t ON d.tariff_id=t.id WHERE d.user_id=? ORDER BY d.created_at DESC", (user_id,)).fetchall()
    db.close()
    return render_template("user_detail.html", user=user, messages=msgs, deposits=deps)

@app.route("/users/<int:user_id>/block", methods=["POST"])
@full_admin_required
def block_user(user_id):
    db = get_db()
    db.execute("UPDATE users SET status='blocked' WHERE id=?", (user_id,))
    db.execute("INSERT INTO admin_logs(admin_id,action,target_user_id,created_at) VALUES(?,?,?,datetime('now'))", (session["admin_id"], "Заблокировал", user_id))
    db.commit()
    db.close()
    flash("Заблокирован", "success")
    return redirect(url_for("user_detail", user_id=user_id))

@app.route("/users/<int:user_id>/unblock", methods=["POST"])
@full_admin_required
def unblock_user(user_id):
    db = get_db()
    db.execute("UPDATE users SET status='active' WHERE id=?", (user_id,))
    db.commit()
    db.close()
    flash("Разблокирован", "success")
    return redirect(url_for("user_detail", user_id=user_id))

@app.route("/tariffs")
@full_admin_required
def tariffs():
    db = get_db()
    t = db.execute("SELECT * FROM tariffs ORDER BY sort_order").fetchall()
    db.close()
    return render_template("tariffs.html", tariffs=t)

@app.route("/tariffs/save", methods=["POST"])
@full_admin_required
def save_tariff():
    db = get_db()
    tid = request.form.get("id", "").strip()
    n = request.form["name"]
    d = request.form.get("description", "")
    try:
        dd = int(request.form["duration_days"])
        pp = float(request.form["profit_percent"])
        mn = float(request.form["min_amount"])
    except (ValueError, KeyError):
        flash("Заполни числовые поля корректно", "error")
        db.close()
        return redirect(url_for("tariffs"))
    if dd <= 0 or pp < 0 or mn <= 0:
        flash("Длительность, %, мин. сумма должны быть > 0", "error")
        db.close()
        return redirect(url_for("tariffs"))
    mx_s = request.form.get("max_amount", "").strip()
    mx = float(mx_s) if mx_s else None
    ia = 1 if request.form.get("is_active") else 0
    iot = 1 if request.form.get("is_one_time") else 0
    rr = 1 if request.form.get("requires_refs") else 0
    if tid:
        db.execute("UPDATE tariffs SET name=?,description=?,duration_days=?,profit_percent=?,min_amount=?,max_amount=?,is_active=?,is_one_time=?,requires_refs=? WHERE id=?", (n, d, dd, pp, mn, mx, ia, iot, rr, tid))
    else:
        db.execute("INSERT INTO tariffs(name,description,duration_days,profit_percent,min_amount,max_amount,is_active,is_one_time,requires_refs,sort_order) VALUES(?,?,?,?,?,?,?,?,?,99)", (n, d, dd, pp, mn, mx, ia, iot, rr))
    db.commit()
    db.close()
    flash("Тариф сохранён", "success")
    return redirect(url_for("tariffs"))

@app.route("/tariffs/delete/<int:tariff_id>", methods=["POST"])
@full_admin_required
def delete_tariff(tariff_id):
    db = get_db()
    used = db.execute("SELECT COUNT(*) FROM deposits WHERE tariff_id=?", (tariff_id,)).fetchone()[0]
    if used:
        db.execute("UPDATE tariffs SET is_active=0 WHERE id=?", (tariff_id,))
        db.commit()
        db.close()
        flash("Тариф использовался во вкладах — отключён вместо удаления", "success")
    else:
        db.execute("DELETE FROM tariffs WHERE id=?", (tariff_id,))
        db.commit()
        db.close()
        flash("Тариф удалён", "success")
    return redirect(url_for("tariffs"))


@app.route("/requisites")
@full_admin_required
def requisites():
    db = get_db()
    r = db.execute("SELECT * FROM requisites ORDER BY id DESC").fetchall()
    db.close()
    return render_template("requisites.html", requisites=r)

@app.route("/requisites/save", methods=["POST"])
@full_admin_required
def save_requisite():
    db = get_db()
    rid = request.form.get("id", "").strip()
    ia = 1 if request.form.get("is_active") else 0
    if ia:
        db.execute("UPDATE requisites SET is_active=0")
    if rid:
        db.execute("UPDATE requisites SET bank_name=?,account_number=?,holder_name=?,is_active=? WHERE id=?", (request.form["bank_name"], request.form["account_number"], request.form["holder_name"], ia, rid))
    else:
        db.execute("INSERT INTO requisites(bank_name,account_number,holder_name,is_active) VALUES(?,?,?,?)", (request.form["bank_name"], request.form["account_number"], request.form["holder_name"], ia))
    db.commit()
    db.close()
    flash("Реквизиты сохранены", "success")
    return redirect(url_for("requisites"))

@app.route("/requisites/delete/<int:rid>", methods=["POST"])
@full_admin_required
def delete_requisite(rid):
    db = get_db()
    db.execute("DELETE FROM requisites WHERE id=?", (rid,))
    db.commit()
    db.close()
    flash("Реквизиты удалены", "success")
    return redirect(url_for("requisites"))


@app.route("/faq")
@full_admin_required
def faq():
    db = get_db()
    items = db.execute("SELECT * FROM faq ORDER BY id DESC").fetchall()
    db.close()
    return render_template("faq.html", faq_items=items)

@app.route("/faq/save", methods=["POST"])
@full_admin_required
def save_faq():
    db = get_db()
    fid = request.form.get("id", "").strip()
    if fid:
        db.execute("UPDATE faq SET question=?,answer=?,updated_at=datetime('now') WHERE id=?", (request.form["question"], request.form["answer"], fid))
    else:
        db.execute("INSERT INTO faq(question,answer) VALUES(?,?)", (request.form["question"], request.form["answer"]))
    db.commit()
    db.close()
    flash("FAQ сохранён", "success")
    return redirect(url_for("faq"))

@app.route("/faq/delete/<int:faq_id>", methods=["POST"])
@full_admin_required
def delete_faq(faq_id):
    db = get_db()
    db.execute("DELETE FROM faq WHERE id=?", (faq_id,))
    db.commit()
    db.close()
    flash("FAQ удалён", "success")
    return redirect(url_for("faq"))

@app.route("/broadcasts")
@full_admin_required
def broadcasts():
    db = get_db()
    t = db.execute("SELECT * FROM tariffs WHERE is_active=1").fetchall()
    h = db.execute("SELECT * FROM broadcasts ORDER BY created_at DESC LIMIT 20").fetchall()
    db.close()
    return render_template("broadcasts.html", tariffs=t, history=h)

@app.route("/broadcasts/send", methods=["POST"])
@full_admin_required
def send_broadcast():
    db = get_db()
    sc = request.form.get("scheduled_at", "").strip()
    if sc:
        sc_val = sc.replace("T", " ")
    else:
        sc_val = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    db.execute("INSERT INTO broadcasts(text,filter_type,filter_tariff_id,scheduled_at,created_at) VALUES(?,?,?,?,datetime('now'))",
        (request.form["text"], request.form.get("filter_type", "all"), request.form.get("filter_tariff_id") or None, sc_val))
    db.commit()
    db.close()
    flash("Рассылка создана", "success")
    return redirect(url_for("broadcasts"))

@app.route("/admins")
@full_admin_required
def admins():
    db = get_db()
    al = db.execute("SELECT * FROM admins ORDER BY added_at DESC").fetchall()
    db.close()
    return render_template("admins.html", admins=al)

@app.route("/admins/add", methods=["POST"])
@full_admin_required
def add_admin():
    db = get_db()
    db.execute("INSERT OR IGNORE INTO admins(telegram_id,name,role,added_at) VALUES(?,?,?,datetime('now'))", (request.form["telegram_id"], request.form["name"], request.form["role"]))
    db.commit()
    db.close()
    flash("Добавлен", "success")
    return redirect(url_for("admins"))

@app.route("/admins/delete/<int:admin_id>", methods=["POST"])
@full_admin_required
def delete_admin(admin_id):
    if admin_id == session["admin_id"]:
        flash("Нельзя удалить себя", "error")
        return redirect(url_for("admins"))
    db = get_db()
    db.execute("DELETE FROM admins WHERE id=?", (admin_id,))
    db.commit()
    db.close()
    flash("Удалён", "success")
    return redirect(url_for("admins"))

@app.route("/settings", methods=["GET", "POST"])
@full_admin_required
def settings():
    db = get_db()
    if request.method == "POST":
        for k in ["director_contact", "refs_required", "bot_name"]:
            db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=datetime('now')", (k, request.form.get(k, "")))
        db.commit()
        flash("Сохранено", "success")
    rows = db.execute("SELECT * FROM settings").fetchall()
    sd = {r["key"]: r["value"] for r in rows}
    db.close()
    return render_template("settings.html", settings=sd)

@app.route("/statistics")
@admin_required
def statistics():
    db = get_db()
    date_from = request.args.get("from", "").strip()
    date_to = request.args.get("to", "").strip()

    where_in = "d.status IN ('confirmed','paid')"
    where_paid = "d.status='paid'"
    range_in = ""
    range_paid = ""
    params_in = []
    params_paid = []
    if date_from:
        range_in += " AND DATE(d.confirmed_at) >= ?"
        params_in.append(date_from)
        range_paid += " AND DATE(d.paid_at) >= ?"
        params_paid.append(date_from)
    if date_to:
        range_in += " AND DATE(d.confirmed_at) <= ?"
        params_in.append(date_to)
        range_paid += " AND DATE(d.paid_at) <= ?"
        params_paid.append(date_to)

    # Aggregate totals
    cash_in_row = db.execute(f"SELECT COALESCE(SUM(d.amount),0) as v, COUNT(*) as c FROM deposits d WHERE {where_in}{range_in}", params_in).fetchone()
    cash_out_row = db.execute(f"SELECT COALESCE(SUM(d.payout_amount),0) as v, COUNT(*) as c FROM deposits d WHERE {where_paid}{range_paid}", params_paid).fetchone()
    pending_row = db.execute("SELECT COALESCE(SUM(amount),0) as v, COUNT(*) as c FROM deposits WHERE status='pending'").fetchone()
    active_row = db.execute("SELECT COALESCE(SUM(payout_amount),0) as v, COUNT(*) as c FROM deposits WHERE status='confirmed'").fetchone()
    rejected_row = db.execute("SELECT COUNT(*) as c, COALESCE(SUM(amount),0) as v FROM deposits WHERE status='rejected'").fetchone()

    cash_in = float(cash_in_row["v"] or 0)
    cash_out = float(cash_out_row["v"] or 0)
    net = cash_in - cash_out

    # Today / 7d / 30d
    period_stats = []
    for label, days in [("Сегодня", 0), ("7 дней", 7), ("30 дней", 30)]:
        if days == 0:
            cond_in = "DATE(confirmed_at) = DATE('now','localtime')"
            cond_out = "DATE(paid_at) = DATE('now','localtime')"
        else:
            cond_in = f"confirmed_at >= datetime('now','-{days} days')"
            cond_out = f"paid_at >= datetime('now','-{days} days')"
        ci = db.execute(f"SELECT COALESCE(SUM(amount),0) v, COUNT(*) c FROM deposits WHERE status IN ('confirmed','paid') AND {cond_in}").fetchone()
        co = db.execute(f"SELECT COALESCE(SUM(payout_amount),0) v, COUNT(*) c FROM deposits WHERE status='paid' AND {cond_out}").fetchone()
        period_stats.append({
            "label": label,
            "in_amount": float(ci["v"] or 0), "in_count": ci["c"],
            "out_amount": float(co["v"] or 0), "out_count": co["c"],
            "net": float(ci["v"] or 0) - float(co["v"] or 0),
        })

    # User growth chart (30 days)
    growth = [dict(r) for r in db.execute("SELECT DATE(registered_at) as date,COUNT(*) as count FROM users WHERE registered_at>=datetime('now','-30 days') GROUP BY DATE(registered_at) ORDER BY date").fetchall()]

    # Daily cash flow (last 30 days)
    cashflow_in = [dict(r) for r in db.execute("SELECT DATE(confirmed_at) as date, COALESCE(SUM(amount),0) as v FROM deposits WHERE status IN ('confirmed','paid') AND confirmed_at>=datetime('now','-30 days') GROUP BY DATE(confirmed_at) ORDER BY date").fetchall()]
    cashflow_out = [dict(r) for r in db.execute("SELECT DATE(paid_at) as date, COALESCE(SUM(payout_amount),0) as v FROM deposits WHERE status='paid' AND paid_at>=datetime('now','-30 days') GROUP BY DATE(paid_at) ORDER BY date").fetchall()]

    # By tariff
    by_tariff = [dict(r) for r in db.execute("""
        SELECT t.name,
               COUNT(d.id) as count,
               COALESCE(SUM(d.amount),0) as total_in,
               COALESCE(SUM(d.payout_amount),0) as total_out,
               COALESCE(SUM(CASE WHEN d.status='paid' THEN d.payout_amount ELSE 0 END),0) as paid_out
        FROM tariffs t LEFT JOIN deposits d ON t.id=d.tariff_id AND d.status IN ('confirmed','paid')
        GROUP BY t.id,t.name
        ORDER BY total_in DESC
    """).fetchall()]

    # Top investors
    top_investors = [dict(r) for r in db.execute("""
        SELECT u.full_name, u.username, u.telegram_id, u.id,
               COUNT(d.id) as cnt,
               COALESCE(SUM(d.amount),0) as total_in,
               COALESCE(SUM(d.payout_amount),0) as total_due
        FROM users u JOIN deposits d ON d.user_id=u.id
        WHERE d.status IN ('confirmed','paid')
        GROUP BY u.id ORDER BY total_in DESC LIMIT 10
    """).fetchall()]

    # Top referrers
    top_refs = [dict(r) for r in db.execute("SELECT u.full_name,u.username,COUNT(r.id) as refs_count FROM users u LEFT JOIN users r ON r.referrer_id=u.id GROUP BY u.id HAVING refs_count>0 ORDER BY refs_count DESC LIMIT 10").fetchall()]

    # Upcoming payouts (next 14 days)
    upcoming = [dict(r) for r in db.execute("""
        SELECT d.id, d.payout_date, d.payout_amount, d.payout_bank, d.payout_phone,
               d.investor_full_name, u.full_name, u.username, u.telegram_id
        FROM deposits d JOIN users u ON u.id=d.user_id
        WHERE d.status='confirmed' AND DATE(d.payout_date) <= DATE('now','+14 days')
        ORDER BY d.payout_date ASC LIMIT 50
    """).fetchall()]
    upcoming_total = sum(float(r["payout_amount"] or 0) for r in upcoming)

    # Recent transactions log (last 50)
    recent_tx = [dict(r) for r in db.execute("""
        SELECT d.id, d.amount, d.payout_amount, d.status, d.confirmed_at, d.paid_at, d.created_at,
               t.name as tariff_name, u.full_name, u.username, u.telegram_id,
               d.payout_bank, d.payout_phone, d.investor_full_name
        FROM deposits d JOIN users u ON u.id=d.user_id LEFT JOIN tariffs t ON t.id=d.tariff_id
        WHERE d.status IN ('confirmed','paid')
        ORDER BY COALESCE(d.paid_at, d.confirmed_at, d.created_at) DESC LIMIT 50
    """).fetchall()]

    # Status breakdown
    status_breakdown = [dict(r) for r in db.execute("SELECT status, COUNT(*) as c, COALESCE(SUM(amount),0) as total FROM deposits GROUP BY status").fetchall()]

    # Users count
    users_total = db.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
    users_active = db.execute("SELECT COUNT(DISTINCT user_id) c FROM deposits WHERE status IN ('confirmed','paid')").fetchone()["c"]

    db.close()
    return render_template("statistics.html",
        growth=growth, by_tariff=by_tariff, top_refs=top_refs, top_investors=top_investors,
        cash_in=cash_in, cash_out=cash_out, net=net,
        cash_in_count=cash_in_row["c"], cash_out_count=cash_out_row["c"],
        pending_amount=float(pending_row["v"] or 0), pending_count=pending_row["c"],
        active_amount=float(active_row["v"] or 0), active_count=active_row["c"],
        rejected_count=rejected_row["c"], rejected_amount=float(rejected_row["v"] or 0),
        period_stats=period_stats,
        cashflow_in=cashflow_in, cashflow_out=cashflow_out,
        upcoming=upcoming, upcoming_total=upcoming_total,
        recent_tx=recent_tx, status_breakdown=status_breakdown,
        users_total=users_total, users_active=users_active,
        date_from=date_from, date_to=date_to,
    )

@app.route("/api/export/transactions")
@full_admin_required
def export_transactions():
    db = get_db()
    rows = db.execute("""
        SELECT d.id, d.amount, d.payout_amount, d.status, d.created_at, d.confirmed_at, d.paid_at, d.payout_date,
               t.name as tariff_name, u.full_name, u.username, u.telegram_id,
               d.investor_full_name, d.payout_bank, d.payout_phone
        FROM deposits d JOIN users u ON u.id=d.user_id LEFT JOIN tariffs t ON t.id=d.tariff_id
        ORDER BY d.created_at DESC
    """).fetchall()
    db.close()
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["ID","Сумма (приход)","Выплата","Статус","Тариф","Создан","Подтверждён","Выплачен","Дата выплаты","ФИО юзера","Username","TG ID","ФИО инвестора","Банк выплаты","Телефон/счёт"])
    for r in rows:
        w.writerow([r["id"], r["amount"], r["payout_amount"], r["status"], r["tariff_name"] or "",
                    r["created_at"] or "", r["confirmed_at"] or "", r["paid_at"] or "", r["payout_date"] or "",
                    r["full_name"] or "", r["username"] or "", r["telegram_id"],
                    r["investor_full_name"] or "", r["payout_bank"] or "", r["payout_phone"] or ""])
    return Response("\ufeff" + out.getvalue(), mimetype="text/csv; charset=utf-8", headers={"Content-Disposition": "attachment; filename=transactions.csv"})

@app.route("/api/export/users")
@full_admin_required
def export_users():
    db = get_db()
    us = db.execute("SELECT * FROM users ORDER BY registered_at DESC").fetchall()
    db.close()
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["ID", "Telegram ID", "Username", "ФИО", "Телефон", "Язык", "Регистрация", "Статус"])
    for u in us:
        w.writerow([u["id"], u["telegram_id"], u["username"], u["full_name"], u["phone"], u["language"], u["registered_at"], u["status"]])
    return Response("\ufeff" + out.getvalue(), mimetype="text/csv; charset=utf-8", headers={"Content-Disposition": "attachment; filename=users.csv"})

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("ADMIN_PANEL_PORT", "8080")), debug=False)
