import asyncio
import html
import ipaddress
import json
import subprocess
from pathlib import Path

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from loguru import logger

from app.config import settings
from app.services.node_provisioner import (
    COUNTRY_FLAGS,
    RU_RELAY_IP,
    _check_ru_subnet,
    _connect_relay_ssh,
    _detect_country,
    _ssh_exec,
    provision_node_async,
)
from app.services.remnawave_client import remnawave_client

router = Router()

_PROVISION_LOCK = asyncio.Lock()


class AddNodeFlow(StatesGroup):
    waiting_ip = State()
    confirm_banned = State()
    waiting_password = State()
    waiting_name = State()


class ChangeIpFlow(StatesGroup):
    waiting_new_ip = State()


def _is_owner_id(user_id: int | None) -> bool:
    return bool(user_id and settings.admin_id and user_id == settings.admin_id)


def _is_owner(message: Message) -> bool:
    return _is_owner_id(message.from_user.id if message.from_user else None)


def _admin_menu_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="🖥️ Ноды и хосты"),
                KeyboardButton(text="🩺 Статус сервера"),
            ],
            [
                KeyboardButton(text="➕ Добавить ноду"),
                KeyboardButton(text="🔄 Сменить IP ноды"),
            ],
            [
                KeyboardButton(text="🔀 Каскад (RU-мост)"),
                KeyboardButton(text="🌐 IP Checker"),
            ],
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Выберите действие в меню…",
    )


@router.message(Command("admin"))
@router.message(
    F.text.func(
        lambda t: bool(t)
        and t.strip().lower() in ("админ", "меню", "админ меню", "админ-меню")
    )
)
async def cmd_admin_menu(message: Message, state: FSMContext):
    if not _is_owner(message):
        return
    await state.clear()
    await message.answer(
        "🛡️ <b>Панель управления JustVPN</b>\n\n"
        "Меню закреплено внизу — просто нажимайте нужную кнопку:",
        parse_mode="HTML",
        reply_markup=_admin_menu_kb(),
    )


@router.message(F.text == "🌐 IP Checker")
async def btn_ip_checker(message: Message):
    if not _is_owner(message):
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🌐 Открыть JustVPN IP Checker",
                    url="https://app.just-cdn.com/ipcheck/",
                )
            ]
        ]
    )
    await message.answer(
        "<b>🌐 Проверка IP и подсетей из РФ</b>\n"
        "• «Проверить до покупки» — вставляете список IP от хостера\n"
        "• «Проверить свою ноду» — проверка работающего сервера",
        parse_mode="HTML",
        reply_markup=kb,
    )


@router.message(F.text == "🩺 Статус сервера")
async def btn_server_status(message: Message):
    if not _is_owner(message):
        return

    def _collect() -> str:
        svcs = [
            "justvpn-backend",
            "justvpn-bot",
            "justvpn-worker",
            "justvpn-watchdog",
            "nginx",
            "justvpn-ipchecker",
        ]
        lines = ["<b>🩺 Статус основного сервера</b>"]
        for s in svcs:
            r = subprocess.run(["systemctl", "is-active", s], capture_output=True, text=True)
            ok = r.stdout.strip() == "active"
            lines.append(f"{'🟢' if ok else '🔴'} <code>{s}</code>")
        df = subprocess.run(["df", "-h", "/"], capture_output=True, text=True).stdout.splitlines()
        if len(df) >= 2:
            parts = df[1].split()
            lines.append(f"\n💾 Диск: {parts[2]} / {parts[1]} ({parts[4]})")
        mem = subprocess.run(["free", "-h"], capture_output=True, text=True).stdout.splitlines()
        if len(mem) >= 2:
            parts = mem[1].split()
            lines.append(f"🧠 RAM: {parts[2]} / {parts[1]} (свободно {parts[-1]})")
        st = Path("/var/lib/justvpn-watchdog/state.json")
        if st.is_file():
            snap = (json.loads(st.read_text(encoding="utf-8")).get("last_quality_snapshot") or {})
            if snap:
                lines.append("\n<b>📡 Последняя проверка нод (Watchdog):</b>")
                for ip, info in snap.items():
                    ru_i = "🟢" if info.get("ru_ok") else "🔴"
                    yt_i = "🟢" if info.get("yt_ok") else "🔴"
                    lines.append(
                        f"• {html.escape(str(info.get('remark') or ip))}: "
                        f"РФ {ru_i} ({html.escape(str(info.get('ru_detail') or ''))}) | "
                        f"YT {yt_i}"
                    )
        return "\n".join(lines)

    try:
        report = await asyncio.to_thread(_collect)
        await message.answer(report, parse_mode="HTML", reply_markup=_admin_menu_kb())
    except Exception as exc:
        await message.answer(f"Ошибка проверки статуса: {exc}")


@router.message(F.text == "🔀 Каскад (RU-мост)")
async def btn_relay_status(message: Message):
    if not _is_owner(message):
        return

    def _collect_relay() -> str:
        ssh = _connect_relay_ssh()
        try:
            _, hap_st, _ = _ssh_exec(ssh, "systemctl is-active haproxy", timeout=10)
            _, cfg, _ = _ssh_exec(ssh, "cat /etc/haproxy/haproxy.cfg", timeout=10)
            _, mem, _ = _ssh_exec(ssh, "free -h | grep Mem", timeout=10)
            _, load, _ = _ssh_exec(ssh, "uptime | awk -F'load average:' '{print $2}'", timeout=10)
        finally:
            ssh.close()
        import re
        routes = re.findall(
            r"(?:# NODE:\s*([^\n]+)\n)?frontend\s+\S+\s+bind\s+\*:(\d+)\s+default_backend\s+\S+\s+backend\s+\S+\s+server\s+\S+\s+([\d.]+:\d+)",
            cfg,
        )
        lines = [
            f"<b>🔀 RU-каскад (<code>{RU_RELAY_IP}</code>)</b>",
            f"• HAProxy: {'🟢 active' if hap_st.strip() == 'active' else '🔴 ' + html.escape(hap_st)}",
            f"• Load:{html.escape(load)}",
        ]
        if mem:
            p = mem.split()
            if len(p) >= 7:
                lines.append(f"• RAM: {p[2]} / {p[1]} (свободно {p[6]})")
        lines.append("\n<b>Активные маршруты:</b>")
        if not routes:
            lines.append("— маршруты не найдены")
        for name, port, target in routes:
            label = f" ({html.escape(name.strip())})" if name else ""
            lines.append(f"• <code>:{port}</code> → <code>{target}</code>{label}")
        return "\n".join(lines)

    try:
        report = await asyncio.to_thread(_collect_relay)
        await message.answer(report, parse_mode="HTML", reply_markup=_admin_menu_kb())
    except Exception as exc:
        await message.answer(f"Ошибка проверки RU-моста: {exc}")


def _cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="addnode:cancel")]
        ]
    )


def _banned_confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Да, всё равно установить",
                    callback_data="addnode:force_yes",
                ),
                InlineKeyboardButton(
                    text="❌ Нет, отмена",
                    callback_data="addnode:cancel",
                ),
            ]
        ]
    )


async def _run_provision(
    message: Message,
    *,
    ip: str,
    password: str,
    display_name: str,
    force: bool,
) -> None:
    if _PROVISION_LOCK.locked():
        await message.answer(
            "⏳ Установка другой ноды уже выполняется. Дождитесь завершения."
        )
        return

    async with _PROVISION_LOCK:
        status_msg = await message.answer(
            f"🚀 Запускаю автоустановку ноды <b>{html.escape(display_name)}</b> "
            f"(<code>{html.escape(ip)}</code>)…\n"
            f"<i>Пароль удалён из чата.</i>",
            parse_mode="HTML",
        )

        async def update_status(step_text: str) -> None:
            try:
                await status_msg.edit_text(
                    f"🚀 <b>{html.escape(display_name)}</b> (<code>{html.escape(ip)}</code>)\n\n"
                    f"{html.escape(step_text)}",
                    parse_mode="HTML",
                )
            except Exception:
                pass

        try:
            report = await provision_node_async(
                ip=ip,
                password=password,
                display_name=display_name,
                force=force,
                progress_cb=update_status,
            )
            await status_msg.edit_text(report, parse_mode="HTML")
        except Exception as exc:
            logger.exception("Auto-provision node failed for {}", ip)
            await status_msg.edit_text(
                f"❌ <b>Не удалось установить ноду</b> (<code>{html.escape(ip)}</code>)\n\n"
                f"<code>{html.escape(str(exc)[:1500])}</code>",
                parse_mode="HTML",
            )


@router.message(Command("nodes"))
@router.message(F.text == "🖥️ Ноды и хосты")
async def cmd_nodes(message: Message):
    if not _is_owner(message):
        return
    try:
        nodes_raw = await asyncio.to_thread(remnawave_client.request, "GET", "/api/nodes")
        hosts_raw = await asyncio.to_thread(remnawave_client.request, "GET", "/api/hosts")
        nodes = nodes_raw.get("response", nodes_raw) if isinstance(nodes_raw, dict) else nodes_raw
        hosts = hosts_raw.get("response", hosts_raw) if isinstance(hosts_raw, dict) else hosts_raw

        lines = ["<b>🖥️ Ноды Remnawave:</b>"]
        for n in (nodes or []):
            icon = "🟢" if n.get("isConnected") and not n.get("isDisabled") else "🔴"
            lines.append(
                f"{icon} <b>{html.escape(str(n.get('name')))}</b> · "
                f"<code>{html.escape(str(n.get('address')))}</code> · "
                f"онлайн: {n.get('usersOnline', 0)}"
            )
        lines.append("\n<b>🌍 Хосты в подписке:</b>")
        for h in (hosts or []):
            icon = "🟢" if not h.get("isDisabled") else "⏸️"
            lines.append(
                f"{icon} {html.escape(str(h.get('remark')))} · "
                f"<code>{html.escape(str(h.get('address')))}:{h.get('port')}</code>"
            )
        await message.answer("\n".join(lines), parse_mode="HTML")
    except Exception as exc:
        await message.answer(f"Ошибка получения нод: {exc}")


# ============================================================
# START ADD NODE FLOW (by text "добавить ноду" or /addnode)
# ============================================================

@router.message(F.text == "➕ Добавить ноду")
@router.message(F.text.func(lambda t: bool(t) and t.strip().lower() in ("добавить ноду", "новая нода")))
async def start_add_node_text(message: Message, state: FSMContext):
    if not _is_owner(message):
        return
    await state.clear()
    await state.set_state(AddNodeFlow.waiting_ip)
    await message.answer(
        "🖥️ <b>Добавление новой ноды</b>\n\n"
        "Шаг 1/3 — отправьте <b>IP-адрес</b> нового сервера:",
        parse_mode="HTML",
        reply_markup=_cancel_kb(),
    )


@router.message(Command("addnode"))
async def cmd_addnode(message: Message, state: FSMContext):
    if not _is_owner(message):
        return

    raw_text = (message.text or "").strip()
    parts = raw_text.split()

    # Interactive mode if called as just "/addnode"
    if len(parts) == 1:
        await state.clear()
        await state.set_state(AddNodeFlow.waiting_ip)
        await message.answer(
            "🖥️ <b>Добавление новой ноды</b>\n\n"
            "Шаг 1/3 — отправьте <b>IP-адрес</b> нового сервера:",
            parse_mode="HTML",
            reply_markup=_cancel_kb(),
        )
        return

    # One-line mode: /addnode IP PASSWORD Name [--force]
    try:
        await message.delete()
    except Exception:
        pass

    force = "--force" in parts
    clean_parts = [p for p in parts[1:] if p != "--force"]
    if len(clean_parts) < 3:
        await message.answer(
            "Напишите просто <b>добавить ноду</b> для пошаговой настройки,\n"
            "либо в одну строку: <code>/addnode IP ПАРОЛЬ Название</code>",
            parse_mode="HTML",
        )
        return

    await _run_provision(
        message,
        ip=clean_parts[0],
        password=clean_parts[1],
        display_name=" ".join(clean_parts[2:]),
        force=force,
    )


# ============================================================
# STEP 1: RECEIVE IP -> CHECK SUBNET FROM RUSSIA
# ============================================================

@router.message(AddNodeFlow.waiting_ip)
async def flow_receive_ip(message: Message, state: FSMContext):
    if not _is_owner(message):
        return

    raw_ip = (message.text or "").strip()
    try:
        ip_str = str(ipaddress.IPv4Address(raw_ip))
    except ValueError:
        await message.answer(
            "Это не похоже на IPv4-адрес. Введите корректный IP (например, <code>48.103.137.30</code>):",
            parse_mode="HTML",
            reply_markup=_cancel_kb(),
        )
        return

    wait_msg = await message.answer(
        f"🔍 Проверяю подсеть <code>{ip_str}</code> из России…",
        parse_mode="HTML",
    )

    gw = ".".join(ip_str.split(".")[:3]) + ".1"
    subnet_ok, subnet_detail = await asyncio.to_thread(_check_ru_subnet, ip_str)
    cc, org = await asyncio.to_thread(_detect_country, ip_str)

    await state.update_data(ip=ip_str, cc=cc, org=org)

    if not subnet_ok:
        await state.set_state(AddNodeFlow.confirm_banned)
        await wait_msg.edit_text(
            f"🚨 <b>Подсеть <code>{gw[:-2]}.0/24</code> в бане в РФ!</b>\n\n"
            f"• IP: <code>{ip_str}</code>\n"
            f"• Хостер: {html.escape(org or cc)}\n"
            f"• Проверка шлюза {gw}: <b>{html.escape(subnet_detail)}</b>\n\n"
            f"Всё равно установить эту ноду?",
            parse_mode="HTML",
            reply_markup=_banned_confirm_kb(),
        )
        return

    await state.set_state(AddNodeFlow.waiting_password)
    await wait_msg.edit_text(
        f"🟢 <b>Подсеть чистая и доступна из РФ!</b>\n"
        f"• IP: <code>{ip_str}</code> ({html.escape(org or cc)})\n"
        f"• Шлюз {gw}: {html.escape(subnet_detail)}\n\n"
        f"Шаг 2/3 — отправьте <b>root-пароль</b> от сервера\n"
        f"<i>(сообщение с паролем будет удалено сразу)</i>:",
        parse_mode="HTML",
        reply_markup=_cancel_kb(),
    )


# ============================================================
# CALLBACKS: FORCE YES / CANCEL
# ============================================================

@router.callback_query(F.data == "addnode:cancel")
async def flow_cancel(callback: CallbackQuery, state: FSMContext):
    if not _is_owner_id(callback.from_user.id if callback.from_user else None):
        await callback.answer()
        return
    await state.clear()
    try:
        await callback.message.edit_text("❌ Добавление ноды отменено.")
    except Exception:
        pass
    await callback.answer()


@router.callback_query(F.data == "addnode:force_yes")
async def flow_force_yes(callback: CallbackQuery, state: FSMContext):
    if not _is_owner_id(callback.from_user.id if callback.from_user else None):
        await callback.answer()
        return
    data = await state.get_data()
    ip_str = data.get("ip")
    if not ip_str:
        await state.clear()
        await callback.answer("Сессия истекла, начните заново.", show_alert=True)
        return
    await state.update_data(force=True)
    await state.set_state(AddNodeFlow.waiting_password)
    try:
        await callback.message.edit_text(
            f"⚠️ Продолжаем установку на <code>{html.escape(ip_str)}</code>.\n\n"
            f"Шаг 2/3 — отправьте <b>root-пароль</b> от сервера\n"
            f"<i>(сообщение с паролем будет удалено сразу)</i>:",
            parse_mode="HTML",
            reply_markup=_cancel_kb(),
        )
    except Exception:
        pass
    await callback.answer()


# ============================================================
# STEP 2: RECEIVE PASSWORD (DELETE IMMEDIATELY) -> ASK NAME
# ============================================================

@router.message(AddNodeFlow.waiting_password)
async def flow_receive_password(message: Message, state: FSMContext):
    if not _is_owner(message):
        return

    password = (message.text or "").strip()
    try:
        await message.delete()
    except Exception:
        pass

    if not password:
        await message.answer("Пароль не может быть пустым. Отправьте пароль:", reply_markup=_cancel_kb())
        return

    data = await state.get_data()
    cc = data.get("cc") or "XX"
    flag = COUNTRY_FLAGS.get(cc, "🌍")
    await state.update_data(password=password)
    await state.set_state(AddNodeFlow.waiting_name)
    await message.answer(
        f"🔐 Пароль принят и удалён из чата.\n\n"
        f"Шаг 3/3 — введите <b>название ноды</b> (например: <code>{flag} Amsterdam 3</code> или <code>Germany 2</code>):",
        parse_mode="HTML",
        reply_markup=_cancel_kb(),
    )


# ============================================================
# STEP 3: RECEIVE NAME -> RUN PROVISION
# ============================================================

@router.message(AddNodeFlow.waiting_name)
async def flow_receive_name(message: Message, state: FSMContext):
    if not _is_owner(message):
        return

    display_name = (message.text or "").strip()
    if not display_name:
        await message.answer("Введите название ноды:", reply_markup=_cancel_kb())
        return

    data = await state.get_data()
    await state.clear()

    ip_str = data.get("ip")
    password = data.get("password")
    if not ip_str or not password:
        await message.answer("Сессия сброшена. Напишите «добавить ноду» ещё раз.")
        return

    await _run_provision(
        message,
        ip=ip_str,
        password=password,
        display_name=display_name,
        force=True,  # Subnet was already checked & confirmed at Step 1
    )


# ============================================================
# CHANGE IP ON EXISTING NODE ("сменить ip" or /changeip)
# ============================================================

@router.message(Command("changeip"))
@router.message(F.text == "🔄 Сменить IP ноды")
@router.message(
    F.text.func(
        lambda t: bool(t)
        and t.strip().lower() in ("сменить ip", "поменять ip", "сменить айпи", "поменять айпи")
    )
)
async def start_change_ip(message: Message, state: FSMContext):
    if not _is_owner(message):
        return
    await state.clear()
    try:
        nodes_raw = await asyncio.to_thread(remnawave_client.request, "GET", "/api/nodes")
        nodes = nodes_raw.get("response", nodes_raw) if isinstance(nodes_raw, dict) else nodes_raw
        if not nodes:
            await message.answer("Ноды в Remnawave не найдены.")
            return
        rows = []
        for n in nodes:
            icon = "🟢" if n.get("isConnected") and not n.get("isDisabled") else "🔴"
            rows.append([
                InlineKeyboardButton(
                    text=f"{icon} {n.get('name')} ({n.get('address')})",
                    callback_data=f"chgip:node:{n.get('uuid')}",
                )
            ])
        rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data="addnode:cancel")])
        await message.answer(
            "🔄 <b>Смена IP на готовой ноде</b>\n\n"
            "Выберите ноду, у которой поменяли IP у хостера:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
    except Exception as exc:
        await message.answer(f"Ошибка получения нод: {exc}")


@router.callback_query(F.data.startswith("chgip:node:"))
async def chgip_select_node(callback: CallbackQuery, state: FSMContext):
    if not _is_owner_id(callback.from_user.id if callback.from_user else None):
        await callback.answer()
        return
    node_uuid = callback.data.split("chgip:node:", 1)[1]
    try:
        raw = await asyncio.to_thread(remnawave_client.request, "GET", f"/api/nodes/{node_uuid}")
        node = raw.get("response", raw) if isinstance(raw, dict) else raw
    except Exception as exc:
        await callback.answer(f"Ошибка: {exc}", show_alert=True)
        return

    await state.update_data(
        chg_node_uuid=node_uuid,
        chg_node_name=node.get("name"),
        chg_old_ip=node.get("address"),
    )
    await state.set_state(ChangeIpFlow.waiting_new_ip)
    try:
        await callback.message.edit_text(
            f"🔄 Нода: <b>{html.escape(str(node.get('name')))}</b>\n"
            f"Старый IP: <code>{html.escape(str(node.get('address')))}</code>\n\n"
            f"Отправьте <b>новый IP-адрес</b>:",
            parse_mode="HTML",
            reply_markup=_cancel_kb(),
        )
    except Exception:
        pass
    await callback.answer()


@router.message(ChangeIpFlow.waiting_new_ip)
async def chgip_receive_ip(message: Message, state: FSMContext):
    if not _is_owner(message):
        return
    raw_ip = (message.text or "").strip()
    try:
        new_ip = str(ipaddress.IPv4Address(raw_ip))
    except ValueError:
        await message.answer(
            "Некорректный IPv4. Введите новый IP (например, <code>5.145.176.213</code>):",
            parse_mode="HTML",
            reply_markup=_cancel_kb(),
        )
        return

    data = await state.get_data()
    await state.clear()
    node_uuid = data.get("chg_node_uuid")
    node_name = data.get("chg_node_name") or "Node"
    old_ip = data.get("chg_old_ip")

    msg = await message.answer(
        f"🔄 Обновляю IP для <b>{html.escape(str(node_name))}</b>: "
        f"<code>{html.escape(str(old_ip))}</code> → <code>{new_ip}</code>…",
        parse_mode="HTML",
    )

    try:
        def _apply_change() -> tuple[int, list[int], bool, str]:
            # 1. Update Node address & ensure enabled
            remnawave_client.request(
                "PATCH",
                "/api/nodes",
                json={"uuid": node_uuid, "address": new_ip, "isDisabled": False},
            )
            # 2. Update RU HAProxy relay backend if this node goes through RU relay
            from app.services.node_provisioner import (
                RU_RELAY_IP,
                _check_ru_ip,
                update_relay_target,
            )
            relay_ports = update_relay_target(str(old_ip), new_ip, 443)

            # 3. Also update any direct Hosts pointing to old_ip
            hosts_raw = remnawave_client.request("GET", "/api/hosts")
            hosts = hosts_raw.get("response", hosts_raw) if isinstance(hosts_raw, dict) else hosts_raw
            updated_hosts = 0
            for h in (hosts or []):
                if str(h.get("address") or "").strip() == str(old_ip):
                    remnawave_client.request(
                        "PATCH",
                        "/api/hosts",
                        json={"uuid": h["uuid"], "address": new_ip, "isDisabled": False},
                    )
                    updated_hosts += 1
            # 4. Wait up to 30s for node to reconnect
            import time
            connected = False
            for _ in range(10):
                time.sleep(3)
                chk = remnawave_client.request("GET", f"/api/nodes/{node_uuid}")
                obj = chk.get("response", chk) if isinstance(chk, dict) else chk
                if obj and obj.get("isConnected"):
                    connected = True
                    break
            # 5. Check endpoint from Russia
            if relay_ports:
                ru_ok, ru_detail = _check_ru_ip(RU_RELAY_IP, relay_ports[0])
            else:
                ru_ok, ru_detail = _check_ru_ip(new_ip, 443)
            return updated_hosts, relay_ports, connected, ("🟢 " if ru_ok else "🟡 ") + ru_detail

        updated_hosts, relay_ports, connected, ru_status = await asyncio.to_thread(_apply_change)
        relay_info = (
            f"• <b>RU-каскад обновлён:</b> порты {', '.join(map(str, relay_ports))} (бесшовно, клиентам обновлять подписку не нужно)\n"
            if relay_ports
            else f"• <b>Обновлено хостов:</b> {updated_hosts}\n"
        )
        await msg.edit_text(
            f"✅ <b>IP успешно обновлён!</b>\n\n"
            f"• <b>Нода:</b> {html.escape(str(node_name))}\n"
            f"• <b>Новый IP ноды:</b> <code>{new_ip}</code>\n"
            f"{relay_info}"
            f"• <b>Подключение к панели:</b> {'🟢 Онлайн' if connected else '🟡 Переподключается (проверьте через минуту)'}\n"
            f"• <b>Доступ из РФ:</b> {html.escape(ru_status)}",
            parse_mode="HTML",
        )
    except Exception as exc:
        logger.exception("Failed to change node IP for {}", node_uuid)
        await msg.edit_text(
            f"❌ <b>Ошибка смены IP:</b>\n<code>{html.escape(str(exc)[:1000])}</code>",
            parse_mode="HTML",
        )
